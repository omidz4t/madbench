// Command relay-ping is a bare-bone Go CLI for provisioning, probing, sending,
// and retrieving encrypted chatmail/madmail messages over SMTP and IMAP.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/ProtonMail/gopenpgp/v3/crypto"
	"github.com/emersion/go-imap/v2"
	"github.com/emersion/go-imap/v2/imapclient"
	"github.com/emersion/go-sasl"
	"github.com/emersion/go-smtp"

	"madbench/tools/relay-ping/internal/chatmail"
	"madbench/tools/relay-ping/internal/mailtransport"
	"madbench/tools/relay-ping/internal/message"
)

// AccountPool is the JSON format saved by `provision` and consumed by other commands.
type AccountPool struct {
	Domain    string             `json:"domain"`
	CreatedAt string             `json:"created_at"`
	Accounts  []chatmail.Account `json:"accounts"`
}

// LatencyStats summarizes millisecond latency distributions.
type LatencyStats struct {
	Count  int     `json:"count"`
	MinMs  float64 `json:"min_ms"`
	AvgMs  float64 `json:"avg_ms"`
	P50Ms  float64 `json:"p50_ms"`
	P95Ms  float64 `json:"p95_ms"`
	P99Ms  float64 `json:"p99_ms"`
	P999Ms float64 `json:"p999_ms"`
	MaxMs  float64 `json:"max_ms"`
}

func CalcStats(vals []float64) LatencyStats {
	if len(vals) == 0 {
		return LatencyStats{}
	}
	s := append([]float64(nil), vals...)
	sort.Float64s(s)
	var sum float64
	for _, v := range s {
		sum += v
	}
	pct := func(p float64) float64 {
		idx := int(math.Round((p / 100.0) * float64(len(s)-1)))
		if idx < 0 {
			idx = 0
		}
		if idx >= len(s) {
			idx = len(s) - 1
		}
		return round2(s[idx])
	}
	return LatencyStats{
		Count:  len(s),
		MinMs:  pct(0),
		AvgMs:  round2(sum / float64(len(s))),
		P50Ms:  pct(50),
		P95Ms:  pct(95),
		P99Ms:  pct(99),
		P999Ms: pct(99.9),
		MaxMs:  pct(100),
	}
}

func round2(v float64) float64 {
	return math.Round(v*100) / 100
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	cmd := os.Args[1]
	args := os.Args[2:]
	var err error
	switch cmd {
	case "provision":
		err = cliProvision(args)
	case "ping":
		err = cliPing(args)
	case "send":
		err = cliSend(args)
	case "inbox-count":
		err = cliInboxCount(args)
	case "imap-retrieve":
		err = cliIMAPRetrieve(args)
	case "idle-scale":
		err = cliIdleScale(args)
	case "chat-swarm":
		err = cliChatSwarm(args)
	case "stress":
		err = cliStress(args)
	case "max-throughput":
		err = cliMaxThroughput(args)
	case "burst":
		err = cliBurst(args)
	case "fan-in":
		err = cliFanIn(args)
	case "-h", "--help", "help":
		usage()
		return
	default:
		fmt.Fprintf(os.Stderr, "unknown subcommand %q\n\n", cmd)
		usage()
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, `Bare-bone relay-ping CLI for Chatmail & Madmail benchmarking

Usage:
  relay-ping <command> [flags]

Commands:
  provision      Provision N accounts via POST /new into a JSON pool
  ping           1-to-1 SMTP -> IMAP IDLE -> FETCH latency probe
  send           Send 1:1 or multi-recipient group encrypted PGP/MIME message(s)
  inbox-count    Report INBOX EXISTS / UIDNEXT for a pooled account
  imap-retrieve  Retrieve all INBOX messages (prefetch + BODY.PEEK[] + delete + CLOSE)
  idle-scale     Ramp persistent TLS IMAP IDLE connections across stepped concurrency levels
  chat-swarm     Open-loop Poisson chat swarm with persistent IDLE workers & group fan-out
  stress         Multi-worker concurrent E2E SMTP -> IMAP IDLE -> DELETE stress test (fair <=8/sender)
  max-throughput Stepped multi-client E2E scaling waves (10w->25w->50w->75w) finding peak & SLO msg/s
  burst          Single-sender multi-connection burst test (measures throughput & rate limits)
  fan-in         Many-senders-to-1-INBOX 1k+ fan-in followed by raw IMAP retrieve + delete leak audit`)
}

// ---------- provision ----------

type ProvisionResult struct {
	Test     string       `json:"test"`
	Domain   string       `json:"domain"`
	Created  int          `json:"created"`
	Errors   int          `json:"errors"`
	ElapsedS float64      `json:"elapsed_s"`
	Latency  LatencyStats `json:"latency"`
}

func RunProvision(ctx context.Context, domain string, count int, rate float64, client *http.Client) (AccountPool, ProvisionResult, error) {
	if count <= 0 {
		return AccountPool{}, ProvisionResult{}, fmt.Errorf("count must be > 0")
	}
	pool := AccountPool{
		Domain:    domain,
		CreatedAt: time.Now().UTC().Format(time.RFC3339),
		Accounts:  make([]chatmail.Account, 0, count),
	}
	var lats []float64
	errs := 0
	var interval time.Duration
	if rate > 0 {
		interval = time.Duration(float64(time.Second) / rate)
	}
	tStart := time.Now()
	for i := 0; i < count; i++ {
		if i > 0 && interval > 0 {
			select {
			case <-ctx.Done():
				return pool, ProvisionResult{}, ctx.Err()
			case <-time.After(interval):
			}
		}
		t0 := time.Now()
		acc, err := chatmail.FetchAccountForDomain(ctx, domain, client)
		if err != nil {
			errs++
			continue
		}
		ms, err := chatmail.ResolveMailSettings(acc, domain)
		if err == nil {
			acc.SMTPAddress = ms.SMTPAddr
			acc.IMAPAddress = ms.IMAPAddr
			acc.SMTPSecurity = ms.SMTPSecurity
			acc.IMAPSecurity = ms.IMAPSecurity
			acc.InsecureTLS = ms.InsecureTLS
		}
		lats = append(lats, float64(time.Since(t0).Microseconds())/1000.0)
		pool.Accounts = append(pool.Accounts, acc)
	}
	res := ProvisionResult{
		Test:     "provision",
		Domain:   domain,
		Created:  len(pool.Accounts),
		Errors:   errs,
		ElapsedS: round2(time.Since(tStart).Seconds()),
		Latency:  CalcStats(lats),
	}
	return pool, res, nil
}

func cliProvision(args []string) error {
	fs := flag.NewFlagSet("provision", flag.ExitOnError)
	domain := fs.String("domain", "", "Relay domain or base URL (required)")
	count := fs.Int("count", 2, "Number of accounts to provision")
	rate := fs.Float64("rate", 1.5, "Provisioning requests per second (0 = unthrottled)")
	outPool := fs.String("out", "accounts.json", "Output JSON path for account pool")
	outStats := fs.String("stats-out", "", "Optional JSON path for provisioning stats (default stdout)")
	_ = fs.Parse(args)
	if *domain == "" {
		return fmt.Errorf("-domain is required")
	}
	pool, res, err := RunProvision(context.Background(), *domain, *count, *rate, nil)
	if err != nil {
		return err
	}
	if err := writeJSON(*outPool, pool); err != nil {
		return err
	}
	return writeJSON(*outStats, res)
}

// ---------- ping ----------

type PingResult struct {
	Test             string       `json:"test"`
	Domain           string       `json:"domain"`
	Count            int          `json:"count"`
	WireSizeBytes    int          `json:"wire_size_bytes"`
	SMTPSubmitMs     LatencyStats `json:"smtp_submit_ms"`
	DeliveryToIDLEMs LatencyStats `json:"delivery_to_idle_ms"`
	IMAPFetchMs      LatencyStats `json:"imap_fetch_ms"`
	TotalE2EMs       LatencyStats `json:"total_e2e_ms"`
}

func RunPing(ctx context.Context, domain string, sender, receiver chatmail.Account, count int, intervalMs, bodyBytes int, dialOpts *mailtransport.DialOptions) (PingResult, error) {
	recvKey, err := message.GenerateKey(receiver.Username)
	if err != nil {
		return PingResult{}, err
	}
	recvPub, err := recvKey.Key.ToPublic()
	if err != nil {
		return PingResult{}, err
	}

	existsCh := make(chan uint32, 128)
	imapClient, err := dialIMAPAccount(ctx, receiver, dialOpts, func(opts *imapclient.Options) {
		opts.UnilateralDataHandler = &imapclient.UnilateralDataHandler{
			Mailbox: func(data *imapclient.UnilateralDataMailbox) {
				if data.NumMessages != nil {
					select {
					case existsCh <- *data.NumMessages:
					default:
					}
				}
			},
		}
	})
	if err != nil {
		return PingResult{}, fmt.Errorf("imap dial: %w", err)
	}
	defer imapClient.Close()

	if err := imapClient.Login(receiver.Username, receiver.Password).Wait(); err != nil {
		return PingResult{}, fmt.Errorf("imap login: %w", err)
	}
	sel, err := imapClient.Select("INBOX", nil).Wait()
	if err != nil {
		return PingResult{}, fmt.Errorf("imap select: %w", err)
	}
	expectedExists := sel.NumMessages

	smtpClient, err := dialSMTPAccount(ctx, sender, dialOpts)
	if err != nil {
		return PingResult{}, fmt.Errorf("smtp dial: %w", err)
	}
	defer smtpClient.Close()

	var smtpMs, idleMs, fetchMs, totalMs []float64
	var wireSize int
	pad := strings.Repeat("P", bodyBytes)

	for i := 0; i < count; i++ {
		if i > 0 && intervalMs > 0 {
			select {
			case <-ctx.Done():
				return PingResult{}, ctx.Err()
			case <-time.After(time.Duration(intervalMs) * time.Millisecond):
			}
		}

		// Drain stale notifications before starting IDLE.
		for len(existsCh) > 0 {
			<-existsCh
		}
		idleCmd, err := imapClient.Idle()
		if err != nil {
			return PingResult{}, fmt.Errorf("imap idle start (iter %d): %w", i, err)
		}

		_, raw, err := message.BuildEncryptedMIME(
			sender.Username,
			[]string{receiver.Username},
			"...",
			fmt.Sprintf("ping-%d %s", i, pad),
			[]*crypto.Key{recvPub},
		)
		if err != nil {
			_ = idleCmd.Close()
			return PingResult{}, err
		}
		wireSize = len(raw)

		t0 := time.Now()
		if err := sendRawSMTP(smtpClient, sender.Username, []string{receiver.Username}, raw); err != nil {
			_ = idleCmd.Close()
			return PingResult{}, fmt.Errorf("smtp send (iter %d): %w", i, err)
		}
		tAccepted := time.Now()

		targetExists := expectedExists + 1
		got := false
		deadline := time.After(30 * time.Second)
		for !got {
			select {
			case n := <-existsCh:
				if n >= targetExists {
					expectedExists = n
					got = true
				}
			case <-deadline:
				_ = idleCmd.Close()
				return PingResult{}, fmt.Errorf("timed out waiting for IDLE EXISTS >= %d (iter %d)", targetExists, i)
			case <-ctx.Done():
				_ = idleCmd.Close()
				return PingResult{}, ctx.Err()
			}
		}
		tIdle := time.Now()

		if err := idleCmd.Close(); err != nil {
			return PingResult{}, fmt.Errorf("imap idle close: %w", err)
		}

		var seqSet imap.SeqSet
		seqSet.AddNum(expectedExists)
		fetchCmd := imapClient.Fetch(seqSet, &imap.FetchOptions{
			UID:         true,
			BodySection: []*imap.FetchItemBodySection{{Peek: true}},
		})
		bufs, err := fetchCmd.Collect()
		if err != nil || len(bufs) == 0 {
			return PingResult{}, fmt.Errorf("imap fetch seq %d: %v", expectedExists, err)
		}
		tFetched := time.Now()

		smtpMs = append(smtpMs, msSince(t0, tAccepted))
		idleMs = append(idleMs, msSince(tAccepted, tIdle))
		fetchMs = append(fetchMs, msSince(tIdle, tFetched))
		totalMs = append(totalMs, msSince(t0, tFetched))
	}

	return PingResult{
		Test:             "ping",
		Domain:           domain,
		Count:            count,
		WireSizeBytes:    wireSize,
		SMTPSubmitMs:     CalcStats(smtpMs),
		DeliveryToIDLEMs: CalcStats(idleMs),
		IMAPFetchMs:      CalcStats(fetchMs),
		TotalE2EMs:       CalcStats(totalMs),
	}, nil
}

func cliPing(args []string) error {
	fs := flag.NewFlagSet("ping", flag.ExitOnError)
	domain := fs.String("domain", "", "Relay domain (required if -accounts omitted)")
	accountsPath := fs.String("accounts", "", "Optional account pool JSON")
	senderIdx := fs.Int("sender-index", 0, "Sender account index in pool")
	recvIdx := fs.Int("receiver-index", 1, "Receiver account index in pool")
	count := fs.Int("count", 10, "Number of ping messages")
	intervalMs := fs.Int("interval-ms", 1050, "Pause between messages in ms")
	bodyBytes := fs.Int("body-bytes", 256, "Plaintext payload size in bytes")
	localIP := fs.String("local-ip", "", "Optional local source IP to bind")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	_ = fs.Parse(args)

	ctx := context.Background()
	var sender, receiver chatmail.Account
	dom := *domain
	if *accountsPath != "" {
		pool, err := loadPool(*accountsPath)
		if err != nil {
			return err
		}
		if *senderIdx >= len(pool.Accounts) || *recvIdx >= len(pool.Accounts) {
			return fmt.Errorf("account index out of range (pool has %d)", len(pool.Accounts))
		}
		sender = pool.Accounts[*senderIdx]
		receiver = pool.Accounts[*recvIdx]
		if dom == "" {
			dom = pool.Domain
		}
	} else {
		if dom == "" {
			return fmt.Errorf("-domain or -accounts is required")
		}
		pool, _, err := RunProvision(ctx, dom, 2, 0, nil)
		if err != nil {
			return err
		}
		if len(pool.Accounts) < 2 {
			return fmt.Errorf("failed to provision 2 accounts for ping")
		}
		sender, receiver = pool.Accounts[0], pool.Accounts[1]
	}

	res, err := RunPing(ctx, dom, sender, receiver, *count, *intervalMs, *bodyBytes, &mailtransport.DialOptions{LocalIP: *localIP})
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

// ---------- send (1:1 or multi-recipient group) ----------

type SendResult struct {
	Test       string       `json:"test"`
	Domain     string       `json:"domain"`
	Sender     string       `json:"sender"`
	Recipients []string     `json:"recipients"`
	Sent       int          `json:"sent"`
	WireBytes  int          `json:"wire_bytes"`
	ElapsedS   float64      `json:"elapsed_s"`
	LatencyMs  LatencyStats `json:"latency_ms"`
}

func RunSend(ctx context.Context, domain string, sender chatmail.Account, recipients []chatmail.Account, count, bodyBytes int, dialOpts *mailtransport.DialOptions) (SendResult, error) {
	if len(recipients) == 0 {
		return SendResult{}, fmt.Errorf("at least one recipient is required")
	}
	rcptAddrs := make([]string, len(recipients))
	pubKeys := make([]*crypto.Key, len(recipients))
	for i, r := range recipients {
		rcptAddrs[i] = r.Username
		kp, err := message.GenerateKey(r.Username)
		if err != nil {
			return SendResult{}, err
		}
		pub, err := kp.Key.ToPublic()
		if err != nil {
			return SendResult{}, err
		}
		pubKeys[i] = pub
	}

	smtpClient, err := dialSMTPAccount(ctx, sender, dialOpts)
	if err != nil {
		return SendResult{}, fmt.Errorf("smtp dial: %w", err)
	}
	defer smtpClient.Close()

	pad := strings.Repeat("S", bodyBytes)
	var lats []float64
	var wireBytes int
	tStart := time.Now()
	for i := 0; i < count; i++ {
		_, raw, err := message.BuildEncryptedMIME(
			sender.Username,
			rcptAddrs,
			"...",
			fmt.Sprintf("send-%d %s", i, pad),
			pubKeys,
		)
		if err != nil {
			return SendResult{}, err
		}
		wireBytes = len(raw)
		t0 := time.Now()
		if err := sendRawSMTP(smtpClient, sender.Username, rcptAddrs, raw); err != nil {
			return SendResult{}, fmt.Errorf("smtp send #%d: %w", i, err)
		}
		lats = append(lats, float64(time.Since(t0).Microseconds())/1000.0)
	}

	return SendResult{
		Test:       "send",
		Domain:     domain,
		Sender:     sender.Username,
		Recipients: rcptAddrs,
		Sent:       count,
		WireBytes:  wireBytes,
		ElapsedS:   round2(time.Since(tStart).Seconds()),
		LatencyMs:  CalcStats(lats),
	}, nil
}

func cliSend(args []string) error {
	fs := flag.NewFlagSet("send", flag.ExitOnError)
	accountsPath := fs.String("accounts", "", "Account pool JSON (required)")
	senderIdx := fs.Int("sender-index", 0, "Sender index in pool")
	recvIndices := fs.String("receiver-indices", "1", "Comma-separated receiver indices (e.g. 1 or 1,2,3 for group)")
	count := fs.Int("count", 1, "Number of messages to send")
	bodyBytes := fs.Int("body-bytes", 256, "Plaintext payload size in bytes")
	localIP := fs.String("local-ip", "", "Optional local source IP to bind")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	_ = fs.Parse(args)

	if *accountsPath == "" {
		return fmt.Errorf("-accounts is required")
	}
	pool, err := loadPool(*accountsPath)
	if err != nil {
		return err
	}
	if *senderIdx < 0 || *senderIdx >= len(pool.Accounts) {
		return fmt.Errorf("sender-index out of range")
	}
	var rcpts []chatmail.Account
	for _, part := range strings.Split(*recvIndices, ",") {
		idx, err := strconv.Atoi(strings.TrimSpace(part))
		if err != nil || idx < 0 || idx >= len(pool.Accounts) {
			return fmt.Errorf("invalid receiver index %q", part)
		}
		rcpts = append(rcpts, pool.Accounts[idx])
	}
	res, err := RunSend(context.Background(), pool.Domain, pool.Accounts[*senderIdx], rcpts, *count, *bodyBytes, &mailtransport.DialOptions{LocalIP: *localIP})
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

// ---------- inbox-count ----------

type InboxCountResult struct {
	Test     string `json:"test"`
	Account  string `json:"account"`
	Exists   uint32 `json:"exists"`
	UIDNext  uint32 `json:"uid_next"`
}

func RunInboxCount(ctx context.Context, acc chatmail.Account, dialOpts *mailtransport.DialOptions) (InboxCountResult, error) {
	c, err := dialIMAPAccount(ctx, acc, dialOpts, nil)
	if err != nil {
		return InboxCountResult{}, err
	}
	defer c.Close()
	if err := c.Login(acc.Username, acc.Password).Wait(); err != nil {
		return InboxCountResult{}, err
	}
	sel, err := c.Select("INBOX", nil).Wait()
	if err != nil {
		return InboxCountResult{}, err
	}
	return InboxCountResult{
		Test:    "inbox-count",
		Account: acc.Username,
		Exists:  sel.NumMessages,
		UIDNext: uint32(sel.UIDNext),
	}, nil
}

func cliInboxCount(args []string) error {
	fs := flag.NewFlagSet("inbox-count", flag.ExitOnError)
	accountsPath := fs.String("accounts", "", "Account pool JSON (required)")
	recvIdx := fs.Int("receiver-index", 0, "Account index in pool")
	localIP := fs.String("local-ip", "", "Optional local source IP to bind")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	_ = fs.Parse(args)
	if *accountsPath == "" {
		return fmt.Errorf("-accounts is required")
	}
	pool, err := loadPool(*accountsPath)
	if err != nil {
		return err
	}
	if *recvIdx < 0 || *recvIdx >= len(pool.Accounts) {
		return fmt.Errorf("receiver-index out of range")
	}
	res, err := RunInboxCount(context.Background(), pool.Accounts[*recvIdx], &mailtransport.DialOptions{LocalIP: *localIP})
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

// ---------- imap-retrieve ----------

type RetrieveResult struct {
	Test                 string       `json:"test"`
	Receiver             string       `json:"receiver"`
	ExistsInitial        uint32       `json:"exists_initial"`
	PrefetchedUIDs       int          `json:"prefetched_uids"`
	BodiesFetched        int          `json:"bodies_fetched"`
	TotalBodyMB          float64      `json:"total_body_mb"`
	LoginMs              float64      `json:"login_ms"`
	SelectMs             float64      `json:"select_ms"`
	PrefetchMs           float64      `json:"prefetch_ms"`
	BodyFetchMs          float64      `json:"body_fetch_ms"`
	StoreDeletedMs       float64      `json:"store_deleted_ms"`
	CloseExpungeMs       float64      `json:"close_expunge_ms"`
	TotalRetrieveMs      float64      `json:"total_retrieve_ms"`
	OverallRetrieveMps   float64      `json:"overall_retrieve_mps"`
	RemainingAfterDelete uint32       `json:"remaining_after_delete"`
	PrefetchBatchMs      LatencyStats `json:"prefetch_batch_ms"`
	BodyFetchBatchMs     LatencyStats `json:"body_fetch_batch_ms"`
}

func RunIMAPRetrieve(ctx context.Context, acc chatmail.Account, prefetchBatch, fetchBatch int, doDelete bool, dialOpts *mailtransport.DialOptions) (RetrieveResult, error) {
	tTotal0 := time.Now()
	c, err := dialIMAPAccount(ctx, acc, dialOpts, nil)
	if err != nil {
		return RetrieveResult{}, fmt.Errorf("imap dial: %w", err)
	}
	defer c.Close()

	tLogin0 := time.Now()
	if err := c.Login(acc.Username, acc.Password).Wait(); err != nil {
		return RetrieveResult{}, fmt.Errorf("imap login: %w", err)
	}
	loginMs := msSince(tLogin0, time.Now())

	tSel0 := time.Now()
	sel, err := c.Select("INBOX", nil).Wait()
	if err != nil {
		return RetrieveResult{}, fmt.Errorf("imap select: %w", err)
	}
	selectMs := msSince(tSel0, time.Now())

	res := RetrieveResult{
		Test:          "imap-retrieve",
		Receiver:      acc.Username,
		ExistsInitial: sel.NumMessages,
		LoginMs:       loginMs,
		SelectMs:      selectMs,
	}
	if sel.NumMessages == 0 {
		res.TotalRetrieveMs = msSince(tTotal0, time.Now())
		return res, nil
	}

	// Step 1: Prefetch UIDs + Message-ID headers in batches (Delta Chat wire pattern).
	tPref0 := time.Now()
	var uids []imap.UID
	var prefBatchMs []float64
	headerSection := &imap.FetchItemBodySection{
		Specifier:    imap.PartSpecifierHeader,
		HeaderFields: []string{"MESSAGE-ID", "X-MICROSOFT-ORIGINAL-MESSAGE-ID", "CHAT-IS-POST-MESSAGE"},
		Peek:         true,
	}
	for start := uint32(1); start <= sel.NumMessages; start += uint32(prefetchBatch) {
		end := start + uint32(prefetchBatch) - 1
		if end > sel.NumMessages {
			end = sel.NumMessages
		}
		var seqSet imap.SeqSet
		seqSet.AddRange(start, end)
		tb := time.Now()
		bufs, err := c.Fetch(seqSet, &imap.FetchOptions{
			UID:         true,
			RFC822Size:  true,
			BodySection: []*imap.FetchItemBodySection{headerSection},
		}).Collect()
		if err != nil {
			return RetrieveResult{}, fmt.Errorf("prefetch %d:%d: %w", start, end, err)
		}
		prefBatchMs = append(prefBatchMs, msSince(tb, time.Now()))
		for _, b := range bufs {
			if b.UID != 0 {
				uids = append(uids, b.UID)
			}
		}
	}
	res.PrefetchedUIDs = len(uids)
	res.PrefetchMs = msSince(tPref0, time.Now())
	res.PrefetchBatchMs = CalcStats(prefBatchMs)

	// Step 2: Fetch full bodies via UID FETCH BODY.PEEK[] in batches.
	tFetch0 := time.Now()
	var bodyBatchMs []float64
	var totalBytes int64
	bodySection := &imap.FetchItemBodySection{Peek: true}
	for i := 0; i < len(uids); i += fetchBatch {
		j := i + fetchBatch
		if j > len(uids) {
			j = len(uids)
		}
		var uidSet imap.UIDSet
		for _, u := range uids[i:j] {
			uidSet.AddNum(u)
		}
		tb := time.Now()
		bufs, err := c.Fetch(uidSet, &imap.FetchOptions{
			UID:         true,
			BodySection: []*imap.FetchItemBodySection{bodySection},
		}).Collect()
		if err != nil {
			return RetrieveResult{}, fmt.Errorf("body fetch batch %d: %w", i, err)
		}
		bodyBatchMs = append(bodyBatchMs, msSince(tb, time.Now()))
		for _, b := range bufs {
			raw := b.FindBodySection(bodySection)
			totalBytes += int64(len(raw))
			res.BodiesFetched++
		}
	}
	res.BodyFetchMs = msSince(tFetch0, time.Now())
	res.BodyFetchBatchMs = CalcStats(bodyBatchMs)
	res.TotalBodyMB = round2(float64(totalBytes) / (1024.0 * 1024.0))

	// Step 3: Mark \Deleted + CLOSE (matches chatmail/core deletion sequence) and verify remaining.
	if doDelete && len(uids) > 0 {
		var delSet imap.UIDSet
		delSet.AddRange(uids[0], uids[len(uids)-1])
		tStore0 := time.Now()
		storeFlags := imap.StoreFlags{
			Op:     imap.StoreFlagsAdd,
			Silent: true,
			Flags:  []imap.Flag{imap.FlagDeleted},
		}
		if err := c.Store(delSet, &storeFlags, nil).Close(); err != nil {
			return RetrieveResult{}, fmt.Errorf("uid store deleted: %w", err)
		}
		res.StoreDeletedMs = msSince(tStore0, time.Now())

		tClose0 := time.Now()
		if err := c.UnselectAndExpunge().Wait(); err != nil {
			return RetrieveResult{}, fmt.Errorf("close/expunge: %w", err)
		}
		res.CloseExpungeMs = msSince(tClose0, time.Now())

		selAfter, err := c.Select("INBOX", nil).Wait()
		if err != nil {
			return RetrieveResult{}, fmt.Errorf("post-delete select: %w", err)
		}
		res.RemainingAfterDelete = selAfter.NumMessages
	}

	res.TotalRetrieveMs = msSince(tTotal0, time.Now())
	if res.TotalRetrieveMs > 0 {
		res.OverallRetrieveMps = round2(float64(res.BodiesFetched) / (res.TotalRetrieveMs / 1000.0))
	}
	return res, nil
}

func cliIMAPRetrieve(args []string) error {
	fs := flag.NewFlagSet("imap-retrieve", flag.ExitOnError)
	accountsPath := fs.String("accounts", "", "Account pool JSON (required)")
	recvIdx := fs.Int("receiver-index", 0, "Receiver account index in pool")
	prefetchBatch := fs.Int("prefetch-batch", 500, "Messages per header prefetch batch")
	fetchBatch := fs.Int("fetch-batch", 50, "Messages per BODY.PEEK[] batch")
	doDelete := fs.Bool("delete", true, "Mark \\Deleted + CLOSE and verify remaining count")
	localIP := fs.String("local-ip", "", "Optional local source IP to bind")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	_ = fs.Parse(args)

	if *accountsPath == "" {
		return fmt.Errorf("-accounts is required")
	}
	pool, err := loadPool(*accountsPath)
	if err != nil {
		return err
	}
	if *recvIdx < 0 || *recvIdx >= len(pool.Accounts) {
		return fmt.Errorf("receiver-index out of range")
	}
	res, err := RunIMAPRetrieve(context.Background(), pool.Accounts[*recvIdx], *prefetchBatch, *fetchBatch, *doDelete, &mailtransport.DialOptions{LocalIP: *localIP})
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

// ---------- helpers ----------

func dialSMTPAccount(ctx context.Context, acc chatmail.Account, dialOpts *mailtransport.DialOptions) (*smtp.Client, error) {
	tlsCfg := mailtransport.TLSConfig(mailtransport.HostFromAddr(acc.SMTPAddress), acc.InsecureTLS)
	c, err := mailtransport.DialSMTP(ctx, acc.SMTPAddress, acc.SMTPSecurity, tlsCfg, dialOpts)
	if err != nil {
		return nil, err
	}
	auth := sasl.NewPlainClient("", acc.Username, acc.Password)
	if err := c.Auth(auth); err != nil {
		c.Close()
		return nil, fmt.Errorf("smtp auth: %w", err)
	}
	return c, nil
}

func dialIMAPAccount(ctx context.Context, acc chatmail.Account, dialOpts *mailtransport.DialOptions, customize func(*imapclient.Options)) (*imapclient.Client, error) {
	tlsCfg := mailtransport.TLSConfig(mailtransport.HostFromAddr(acc.IMAPAddress), acc.InsecureTLS)
	return mailtransport.DialIMAP(ctx, acc.IMAPAddress, acc.IMAPSecurity, nil, tlsCfg, dialOpts, customize)
}

func sendRawSMTP(c *smtp.Client, from string, to []string, raw []byte) error {
	if err := c.Mail(from, nil); err != nil {
		return err
	}
	for _, r := range to {
		if err := c.Rcpt(r, nil); err != nil {
			return err
		}
	}
	wc, err := c.Data()
	if err != nil {
		return err
	}
	if _, err := io.Copy(wc, bytes.NewReader(raw)); err != nil {
		_ = wc.Close()
		return err
	}
	return wc.Close()
}

func loadPool(path string) (AccountPool, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return AccountPool{}, err
	}
	var pool AccountPool
	if err := json.Unmarshal(raw, &pool); err != nil {
		return AccountPool{}, err
	}
	return pool, nil
}

func writeJSON(path string, v any) error {
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	b = append(b, '\n')
	if path == "" || path == "-" {
		_, err = os.Stdout.Write(b)
		return err
	}
	return os.WriteFile(path, b, 0o644)
}

func msSince(a, b time.Time) float64 {
	return round2(float64(b.Sub(a).Microseconds()) / 1000.0)
}

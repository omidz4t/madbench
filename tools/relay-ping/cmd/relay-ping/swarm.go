package main

import (
	"bytes"
	"context"
	"encoding/csv"
	"encoding/binary"
	"flag"
	"fmt"
	"math"
	"math/rand"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/ProtonMail/gopenpgp/v3/crypto"
	"github.com/emersion/go-imap/v2"
	"github.com/emersion/go-imap/v2/imapclient"
	"github.com/emersion/go-sasl"

	"madbench/tools/relay-ping/internal/chatmail"
	"madbench/tools/relay-ping/internal/mailtransport"
	"madbench/tools/relay-ping/internal/message"
)

// ---------- CIDR multi-IP pool ----------

type cidrIPPool struct {
	baseIP uint32
	size   uint32
}

func newCIDRIPPool(cidr string) (*cidrIPPool, error) {
	cidr = strings.TrimSpace(cidr)
	if cidr == "" {
		return nil, nil
	}
	ip, ipNet, err := net.ParseCIDR(cidr)
	if err != nil {
		return nil, fmt.Errorf("invalid -src-cidr %q: %w", cidr, err)
	}
	v4 := ip.To4()
	if v4 == nil {
		return nil, fmt.Errorf("-src-cidr %q must be an IPv4 CIDR", cidr)
	}
	ones, bits := ipNet.Mask.Size()
	if bits != 32 || ones >= 31 {
		return nil, fmt.Errorf("-src-cidr %q prefix too small", cidr)
	}
	hostBits := uint32(32 - ones)
	total := uint32(1) << hostBits
	base := binary.BigEndian.Uint32(ipNet.IP.To4())
	// Skip network (.0) and broadcast (.max) addresses.
	return &cidrIPPool{baseIP: base + 1, size: total - 2}, nil
}

func (p *cidrIPPool) ipFor(index int) string {
	if p == nil || p.size == 0 {
		return ""
	}
	offset := uint32(index) % p.size
	var b [4]byte
	binary.BigEndian.PutUint32(b[:], p.baseIP+offset)
	return net.IP(b[:]).String()
}

// ---------- idle-scale ----------

type IdleScaleStepResult struct {
	TargetConnections int          `json:"target_connections"`
	Connected         int          `json:"connected"`
	Failed            int          `json:"failed"`
	HoldSec           float64      `json:"hold_sec"`
	HandshakeMs       LatencyStats `json:"handshake_ms"`
}

type IdleScaleResult struct {
	Test         string                `json:"test"`
	Domain       string                `json:"domain"`
	SrcCIDR      string                `json:"src_cidr,omitempty"`
	MaxConnected int                   `json:"max_connected"`
	Steps        []IdleScaleStepResult `json:"steps"`
}

func parseIntCSV(raw string) ([]int, error) {
	var out []int
	for _, part := range strings.Split(raw, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		n, err := strconv.Atoi(part)
		if err != nil || n <= 0 {
			return nil, fmt.Errorf("invalid positive integer %q", part)
		}
		out = append(out, n)
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("no steps provided")
	}
	return out, nil
}

func accountDomain(acc chatmail.Account) string {
	if idx := strings.LastIndex(acc.Username, "@"); idx >= 0 && idx+1 < len(acc.Username) {
		return acc.Username[idx+1:]
	}
	host, _, err := net.SplitHostPort(acc.SMTPAddress)
	if err == nil {
		return host
	}
	return acc.SMTPAddress
}

func hostOf(addr string) string {
	host, _, err := net.SplitHostPort(addr)
	if err == nil {
		return host
	}
	return addr
}

func RunIdleScale(
	ctx context.Context,
	accounts []chatmail.Account,
	steps []int,
	hold time.Duration,
	concurrency int,
	srcCIDR string,
) (IdleScaleResult, error) {
	if len(accounts) == 0 {
		return IdleScaleResult{}, fmt.Errorf("no accounts available for idle-scale")
	}
	ipPool, err := newCIDRIPPool(srcCIDR)
	if err != nil {
		return IdleScaleResult{}, err
	}
	if concurrency <= 0 {
		concurrency = 64
	}

	res := IdleScaleResult{
		Test:    "idle-scale",
		Domain:  accountDomain(accounts[0]),
		SrcCIDR: srcCIDR,
	}

	for _, stepN := range steps {
		if stepN > len(accounts) {
			stepN = len(accounts)
		}
		sem := make(chan struct{}, concurrency)
		type activeConn struct {
			cli  *imapclient.Client
			idle *imapclient.IdleCommand
		}
		var (
			mu      sync.Mutex
			conns   []activeConn
			lats    []float64
			failed  int
			wg      sync.WaitGroup
		)

		for i := 0; i < stepN; i++ {
			wg.Add(1)
			sem <- struct{}{}
			go func(idx int, acc chatmail.Account) {
				defer wg.Done()
				defer func() { <-sem }()
				t0 := time.Now()
				opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(idx), Timeout: 15 * time.Second}
				tlsCfg := mailtransport.TLSConfig(hostOf(acc.IMAPAddress), true)
				cli, dialErr := mailtransport.DialIMAP(ctx, acc.IMAPAddress, acc.IMAPSecurity, nil, tlsCfg, opts, nil)
				if dialErr != nil {
					mu.Lock()
					failed++
					mu.Unlock()
					return
				}
				if err := cli.Login(acc.Username, acc.Password).Wait(); err != nil {
					_ = cli.Close()
					mu.Lock()
					failed++
					mu.Unlock()
					return
				}
				if _, err := cli.Select("INBOX", nil).Wait(); err != nil {
					_ = cli.Close()
					mu.Lock()
					failed++
					mu.Unlock()
					return
				}
				idleCmd, err := cli.Idle()
				if err != nil {
					_ = cli.Close()
					mu.Lock()
					failed++
					mu.Unlock()
					return
				}
				elapsedMs := float64(time.Since(t0).Microseconds()) / 1000.0
				mu.Lock()
				conns = append(conns, activeConn{cli: cli, idle: idleCmd})
				lats = append(lats, elapsedMs)
				mu.Unlock()
			}(i, accounts[i])
		}
		wg.Wait()

		if hold > 0 {
			select {
			case <-time.After(hold):
			case <-ctx.Done():
			}
		}

		// Cleanly close all IDLE sessions.
		var closeWg sync.WaitGroup
		for _, ac := range conns {
			closeWg.Add(1)
			go func(c activeConn) {
				defer closeWg.Done()
				_ = c.idle.Close()
				_ = c.cli.Logout().Wait()
				_ = c.cli.Close()
			}(ac)
		}
		closeWg.Wait()

		connected := len(conns)
		if connected > res.MaxConnected {
			res.MaxConnected = connected
		}
		res.Steps = append(res.Steps, IdleScaleStepResult{
			TargetConnections: stepN,
			Connected:         connected,
			Failed:            failed,
			HoldSec:           round2(hold.Seconds()),
			HandshakeMs:       CalcStats(lats),
		})
	}
	return res, nil
}

func cliIdleScale(args []string) error {
	fs := flag.NewFlagSet("idle-scale", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain (required if -accounts omitted)")
	accountsPath := fs.String("accounts", "", "Optional account pool JSON")
	stepsStr := fs.String("steps", "100,250,500", "Comma-separated IMAP IDLE connection counts")
	holdSec := fs.Float64("hold-sec", 5.0, "Seconds to hold each IDLE concurrency step")
	concurrency := fs.Int("concurrency", 64, "Max concurrent dial/login goroutines")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for per-user local source IP binding")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	steps, err := parseIntCSV(*stepsStr)
	if err != nil {
		return err
	}
	maxStep := 0
	for _, s := range steps {
		if s > maxStep {
			maxStep = s
		}
	}
	ctx := context.Background()
	var accounts []chatmail.Account
	if *accountsPath != "" {
		pool, err := loadPool(*accountsPath)
		if err != nil {
			return err
		}
		accounts = pool.Accounts
	} else {
		if *domain == "" {
			return fmt.Errorf("-domain or -accounts is required")
		}
		pool, _, err := RunProvision(ctx, *domain, maxStep, 0, &http.Client{Timeout: 20 * time.Second})
		if err != nil {
			return err
		}
		accounts = pool.Accounts
	}
	res, err := RunIdleScale(ctx, accounts, steps, time.Duration(*holdSec*float64(time.Second)), *concurrency, *srcCIDR)
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

// ---------- chat-swarm (open-loop Poisson + persistent IDLE pool + group fan-out) ----------

type SwarmConfig struct {
	Mode          string // "realistic" | "group-media" | "group-cascade" | "soak"
	RateRPS       float64
	Duration      time.Duration
	Drain         time.Duration
	SrcCIDR       string
	GroupSize     int
	BodyBytes     int
	MediaBytes    int
	Bg1to1Count   int
	Senders       int
	MockMXAddr    string
	RemoteFailPct float64
	CSVOutPath    string
	Seed          int64
}

type trackedMsg struct {
	id          string
	class       string
	scheduledAt time.Time
	smtpDoneAt  time.Time
	expected    int
	mu          sync.Mutex
	recvUsers   map[int]struct{}
	recvTimes   []time.Time
}

type SwarmClassStats struct {
	Sent        int          `json:"sent"`
	Delivered   int          `json:"delivered"`
	TotalE2EMs  LatencyStats `json:"total_e2e_ms"`
	GroupSkewMs LatencyStats `json:"group_skew_ms,omitempty"`
}

type SwarmResult struct {
	Test           string                     `json:"test"`
	Mode           string                     `json:"mode"`
	Domain         string                     `json:"domain"`
	Users          int                        `json:"users"`
	TargetRateRPS  float64                    `json:"target_rate_rps"`
	AchievedRPS    float64                    `json:"achieved_rps"`
	DurationSec    float64                    `json:"duration_sec"`
	SentMessages   int                        `json:"sent_messages"`
	ExpectedRecvs  int                        `json:"expected_deliveries"`
	DeliveredRecvs int                        `json:"delivered_deliveries"`
	SendErrors     int                        `json:"send_errors"`
	DeliveryRatio  float64                    `json:"delivery_ratio"`
	SMTPSubmitMs   LatencyStats               `json:"smtp_submit_ms"`
	TotalE2EMs     LatencyStats               `json:"total_e2e_ms"`
	GroupFirstMs   LatencyStats               `json:"group_first_ms,omitempty"`
	GroupLastMs    LatencyStats               `json:"group_last_ms,omitempty"`
	GroupSkewMs    LatencyStats               `json:"group_skew_ms,omitempty"`
	ByClass        map[string]SwarmClassStats `json:"by_class"`
	SampleErrors   []string                   `json:"sample_errors,omitempty"`
}

func extractHeaderValue(raw []byte, headerName string) string {
	prefix := strings.ToLower(headerName) + ":"
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimRight(line, "\r")
		if line == "" {
			break
		}
		if strings.HasPrefix(strings.ToLower(line), prefix) {
			return strings.TrimSpace(line[len(prefix):])
		}
	}
	return ""
}

func RunChatSwarm(ctx context.Context, accounts []chatmail.Account, cfg SwarmConfig) (SwarmResult, error) {
	if len(accounts) < 2 {
		return SwarmResult{}, fmt.Errorf("chat-swarm requires at least 2 accounts (got %d)", len(accounts))
	}
	if cfg.RateRPS <= 0 {
		cfg.RateRPS = 2.0
	}
	if cfg.Duration <= 0 {
		cfg.Duration = 10 * time.Second
	}
	if cfg.Drain <= 0 {
		cfg.Drain = 8 * time.Second
	}
	if cfg.BodyBytes <= 0 {
		cfg.BodyBytes = 1024
	}
	if cfg.MediaBytes <= 0 {
		cfg.MediaBytes = 262144
	}
	if cfg.GroupSize < 2 {
		cfg.GroupSize = minInt(5, len(accounts))
	}
	if cfg.GroupSize > len(accounts) {
		cfg.GroupSize = len(accounts)
	}
	if cfg.Mode == "" {
		cfg.Mode = "realistic"
	}

	ipPool, err := newCIDRIPPool(cfg.SrcCIDR)
	if err != nil {
		return SwarmResult{}, err
	}

	// Pre-generate 1 Curve25519 PGP keypair per user so message encryption is realistic & fast.
	keys := make([]*crypto.Key, len(accounts))
	for i, acc := range accounts {
		kp, err := message.GenerateKey(acc.Username)
		if err != nil {
			return SwarmResult{}, fmt.Errorf("keygen %s: %w", acc.Username, err)
		}
		pub, err := kp.Key.ToPublic()
		if err != nil {
			return SwarmResult{}, fmt.Errorf("pubkey %s: %w", acc.Username, err)
		}
		keys[i] = pub
	}

	// Tracked messages map: message-id -> *trackedMsg
	var (
		trackMu   sync.RWMutex
		tracked   = make(map[string]*trackedMsg)
		encMu     sync.Mutex
		smtpMu    sync.Mutex
		smtpLats  []float64
		errMu     sync.Mutex
		sampleErr []string
		sendErrs  int64
		sentCount int64
		recvCount int64
		expCount  int64
	)
	recordSwarmErr := func(e error) {
		if e == nil {
			return
		}
		atomic.AddInt64(&sendErrs, 1)
		errMu.Lock()
		if len(sampleErr) < 8 {
			sampleErr = append(sampleErr, e.Error())
		}
		errMu.Unlock()
	}

	// Start 1 persistent TLS :993 IMAP IDLE worker goroutine per account.
	workerCtx, cancelWorkers := context.WithCancel(ctx)
	var workerWg sync.WaitGroup
	readyCh := make(chan error, len(accounts))

	for i, acc := range accounts {
		workerWg.Add(1)
		go func(idx int, account chatmail.Account) {
			defer workerWg.Done()
			notifyCh := make(chan struct{}, 32)
			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(idx), Timeout: 15 * time.Second}
			tlsCfg := mailtransport.TLSConfig(hostOf(account.IMAPAddress), true)
			cli, err := mailtransport.DialIMAP(
				workerCtx,
				account.IMAPAddress,
				account.IMAPSecurity,
				nil,
				tlsCfg,
				opts,
				func(o *imapclient.Options) {
					o.UnilateralDataHandler = &imapclient.UnilateralDataHandler{
						Mailbox: func(data *imapclient.UnilateralDataMailbox) {
							if data.NumMessages != nil {
								select {
								case notifyCh <- struct{}{}:
								default:
								}
							}
						},
					}
				},
			)
			if err != nil {
				readyCh <- fmt.Errorf("imap dial %s: %w", account.Username, err)
				return
			}
			defer func() {
				_ = cli.Logout().Wait()
				_ = cli.Close()
			}()
			if err := cli.Login(account.Username, account.Password).Wait(); err != nil {
				readyCh <- fmt.Errorf("imap login %s: %w", account.Username, err)
				return
			}
			if _, err := cli.Select("INBOX", nil).Wait(); err != nil {
				readyCh <- fmt.Errorf("imap select %s: %w", account.Username, err)
				return
			}
			readyCh <- nil

			seenUIDs := make(map[imap.UID]struct{})
			fetchAndDelete := func() {
				var seqSet imap.SeqSet
				seqSet.AddRange(1, 0)
				fetchOpts := &imap.FetchOptions{
					UID:         true,
					BodySection: []*imap.FetchItemBodySection{{Peek: true}},
				}
				msgs, err := cli.Fetch(seqSet, fetchOpts).Collect()
				if err != nil || len(msgs) == 0 {
					return
				}
				var uidSet imap.UIDSet
				for _, m := range msgs {
					if _, dup := seenUIDs[m.UID]; dup {
						continue
					}
					seenUIDs[m.UID] = struct{}{}
					uidSet.AddNum(m.UID)
					var raw []byte
					for _, b := range m.BodySection {
						raw = b.Bytes
						break
					}
					msgID := strings.Trim(extractHeaderValue(raw, "Message-ID"), "<> ")
					if msgID != "" {
						trackMu.RLock()
						tm := tracked[msgID]
						trackMu.RUnlock()
						if tm != nil {
							now := time.Now()
							tm.mu.Lock()
							if tm.recvUsers == nil {
								tm.recvUsers = make(map[int]struct{}, tm.expected)
							}
							if _, seenUser := tm.recvUsers[idx]; !seenUser {
								tm.recvUsers[idx] = struct{}{}
								tm.recvTimes = append(tm.recvTimes, now)
								atomic.AddInt64(&recvCount, 1)
							}
							tm.mu.Unlock()
						}
					}
				}
				if len(uidSet) > 0 {
					_ = cli.Store(uidSet, &imap.StoreFlags{
						Op:     imap.StoreFlagsAdd,
						Silent: true,
						Flags:  []imap.Flag{imap.FlagDeleted},
					}, nil).Close()
					_ = cli.Expunge().Close()
				}
			}

			for {
				if workerCtx.Err() != nil {
					return
				}
				idleCmd, err := cli.Idle()
				if err != nil {
					return
				}
				select {
				case <-notifyCh:
					_ = idleCmd.Close()
					fetchAndDelete()
				case <-time.After(1500 * time.Millisecond):
					_ = idleCmd.Close()
					fetchAndDelete()
				case <-workerCtx.Done():
					_ = idleCmd.Close()
					return
				}
			}
		}(i, acc)
	}

	for range accounts {
		if err := <-readyCh; err != nil {
			cancelWorkers()
			workerWg.Wait()
			return SwarmResult{}, err
		}
	}

	// Open-loop dispatch helper
	var sendWg sync.WaitGroup
	sendSem := make(chan struct{}, minInt(64, maxInt(4, len(accounts)*2)))
	var seqNum int64

	dispatch := func(class string, senderIdx int, rcptIdxs []int, bodyBytes int, scheduledAt time.Time) {
		sendWg.Add(1)
		sendSem <- struct{}{}
		go func() {
			defer sendWg.Done()
			defer func() { <-sendSem }()

			n := atomic.AddInt64(&seqNum, 1)
			sender := accounts[senderIdx]
			rcptEmails := make([]string, len(rcptIdxs))
			rcptKeys := make([]*crypto.Key, len(rcptIdxs))
			for i, rIdx := range rcptIdxs {
				rcptEmails[i] = accounts[rIdx].Username
				rcptKeys[i] = keys[rIdx]
			}
			payload := string(bytes.Repeat([]byte("A"), bodyBytes))
			encMu.Lock()
			rawMsgID, wire, err := message.BuildEncryptedMIME(
				sender.Username,
				rcptEmails,
				fmt.Sprintf("madbench-%s-%d", class, n),
				payload,
				rcptKeys,
			)
			encMu.Unlock()
			if err != nil {
				atomic.AddInt64(&sendErrs, 1)
				return
			}
			msgID := strings.Trim(rawMsgID, "<> ")
			tm := &trackedMsg{
				id:          msgID,
				class:       class,
				scheduledAt: scheduledAt,
				expected:    len(rcptEmails),
			}
			trackMu.Lock()
			tracked[msgID] = tm
			trackMu.Unlock()
			atomic.AddInt64(&expCount, int64(len(rcptEmails)))

			tSMTP := time.Now()
			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(senderIdx), Timeout: 25 * time.Second}
			tlsCfg := mailtransport.TLSConfig(hostOf(sender.SMTPAddress), true)
			var sendErr error
			for attempt := 0; attempt < 3; attempt++ {
				if attempt > 0 {
					time.Sleep(time.Duration(180*attempt) * time.Millisecond)
				}
				c, derr := mailtransport.DialSMTP(ctx, sender.SMTPAddress, sender.SMTPSecurity, tlsCfg, opts)
				if derr != nil {
					sendErr = derr
					continue
				}
				if aerr := c.Auth(sasl.NewPlainClient("", sender.Username, sender.Password)); aerr != nil {
					_ = c.Close()
					sendErr = aerr
					continue
				}
				if serr := c.SendMail(sender.Username, rcptEmails, bytes.NewReader(wire)); serr != nil {
					_ = c.Close()
					sendErr = serr
					low := strings.ToLower(serr.Error())
					// Retry transient 4xx / busy / locked / disconnect errors
					if isRateLimitErr(serr) || strings.Contains(low, "busy") || strings.Contains(low, "locked") || strings.Contains(low, "eof") || strings.Contains(low, "reset") {
						continue
					}
					break
				}
				_ = c.Quit()
				_ = c.Close()
				sendErr = nil
				break
			}
			if sendErr != nil {
				recordSwarmErr(sendErr)
				return
			}
			doneAt := time.Now()
			tm.smtpDoneAt = doneAt
			smtpMs := float64(doneAt.Sub(tSMTP).Microseconds()) / 1000.0
			smtpMu.Lock()
			smtpLats = append(smtpLats, smtpMs)
			smtpMu.Unlock()
			atomic.AddInt64(&sentCount, 1)
		}()
	}

	rng := rand.New(rand.NewSource(cfg.Seed + time.Now().UnixNano()))
	tRunStart := time.Now()

	switch cfg.Mode {
	case "group-media":
		// [G1]: 1 large media message to group_size-1 recipients + concurrent 1:1 text messages
		rcpts := make([]int, 0, cfg.GroupSize-1)
		for i := 1; i < cfg.GroupSize; i++ {
			rcpts = append(rcpts, i)
		}
		dispatch("group_media", 0, rcpts, cfg.MediaBytes, time.Now())
		bgCount := cfg.Bg1to1Count
		if bgCount <= 0 {
			bgCount = 4
		}
		for b := 0; b < bgCount; b++ {
			sIdx := b % len(accounts)
			rIdx := (sIdx + 1) % len(accounts)
			dispatch("bg_1to1_text", sIdx, []int{rIdx}, 2048, time.Now())
			time.Sleep(150 * time.Millisecond)
		}
	case "group-cascade":
		// [G2]: simultaneous multi-sender burst into the same group
		numSenders := cfg.Senders
		if numSenders <= 0 {
			numSenders = minInt(6, cfg.GroupSize)
		}
		if numSenders > cfg.GroupSize {
			numSenders = cfg.GroupSize
		}
		for s := 0; s < numSenders; s++ {
			rcpts := make([]int, 0, cfg.GroupSize-1)
			for m := 0; m < cfg.GroupSize; m++ {
				if m != s {
					rcpts = append(rcpts, m)
				}
			}
			dispatch("group_cascade", s, rcpts, cfg.BodyBytes, time.Now())
		}
	default:
		// Open-loop Poisson scheduler ("realistic" or "soak")
		deadline := tRunStart.Add(cfg.Duration)
		nextFire := tRunStart
		for time.Now().Before(deadline) {
			if ctx.Err() != nil {
				break
			}
			if wait := time.Until(nextFire); wait > 0 {
				select {
				case <-time.After(wait):
				case <-ctx.Done():
					break
				}
			}
			scheduled := nextFire
			// Exponential inter-arrival time for true Poisson arrivals
			expSec := -math.Log(1.0-rng.Float64()) / cfg.RateRPS
			nextFire = nextFire.Add(time.Duration(expSec * float64(time.Second)))

			senderIdx := rng.Intn(len(accounts))
			roll := rng.Float64()
			if cfg.Mode == "realistic" && len(accounts) >= 4 && roll < 0.25 {
				// Group message
				k := minInt(cfg.GroupSize, len(accounts))
				rcpts := make([]int, 0, k-1)
				for j := 0; j < len(accounts) && len(rcpts) < k-1; j++ {
					idx := (senderIdx + 1 + j) % len(accounts)
					if idx != senderIdx {
						rcpts = append(rcpts, idx)
					}
				}
				dispatch("group_chat", senderIdx, rcpts, cfg.BodyBytes, scheduled)
			} else {
				rcptIdx := (senderIdx + 1 + rng.Intn(len(accounts)-1)) % len(accounts)
				class := "1to1_text"
				sz := cfg.BodyBytes
				if cfg.Mode == "realistic" && roll >= 0.85 {
					class = "1to1_media"
					sz = minInt(cfg.MediaBytes, 65536)
				}
				dispatch(class, senderIdx, []int{rcptIdx}, sz, scheduled)
			}
		}
	}

	sendWg.Wait()
	elapsedRun := time.Since(tRunStart).Seconds()

	// Drain in-flight IMAP deliveries up to cfg.Drain
	drainDeadline := time.Now().Add(cfg.Drain)
	for time.Now().Before(drainDeadline) {
		if atomic.LoadInt64(&recvCount) >= atomic.LoadInt64(&expCount) {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}

	cancelWorkers()
	workerWg.Wait()

	// Aggregate latency funnel & per-class metrics
	var (
		allE2E     []float64
		grpFirst   []float64
		grpLast    []float64
		grpSkew    []float64
		classE2E   = make(map[string][]float64)
		classSkew  = make(map[string][]float64)
		classSent  = make(map[string]int)
		classDeliv = make(map[string]int)
		csvRows    [][]string
	)

	trackMu.RLock()
	for _, tm := range tracked {
		classSent[tm.class]++
		tm.mu.Lock()
		recvs := append([]time.Time(nil), tm.recvTimes...)
		tm.mu.Unlock()
		classDeliv[tm.class] += len(recvs)

		var firstMs, lastMs float64
		for i, rt := range recvs {
			ms := float64(rt.Sub(tm.scheduledAt).Microseconds()) / 1000.0
			if ms < 0 {
				ms = 0
			}
			allE2E = append(allE2E, ms)
			classE2E[tm.class] = append(classE2E[tm.class], ms)
			if i == 0 || ms < firstMs {
				firstMs = ms
			}
			if i == 0 || ms > lastMs {
				lastMs = ms
			}
			if cfg.CSVOutPath != "" {
				csvRows = append(csvRows, []string{
					tm.id, tm.class, fmt.Sprintf("%.2f", ms),
				})
			}
		}
		if tm.expected > 1 && len(recvs) > 0 {
			skew := lastMs - firstMs
			grpFirst = append(grpFirst, firstMs)
			grpLast = append(grpLast, lastMs)
			grpSkew = append(grpSkew, skew)
			classSkew[tm.class] = append(classSkew[tm.class], skew)
		}
	}
	trackMu.RUnlock()

	if cfg.CSVOutPath != "" {
		if f, err := os.Create(cfg.CSVOutPath); err == nil {
			w := csv.NewWriter(f)
			_ = w.Write([]string{"message_id", "class", "e2e_ms"})
			_ = w.WriteAll(csvRows)
			w.Flush()
			_ = f.Close()
		}
	}

	byClass := make(map[string]SwarmClassStats, len(classSent))
	for cls, sCnt := range classSent {
		byClass[cls] = SwarmClassStats{
			Sent:        sCnt,
			Delivered:   classDeliv[cls],
			TotalE2EMs:  CalcStats(classE2E[cls]),
			GroupSkewMs: CalcStats(classSkew[cls]),
		}
	}

	exp := int(atomic.LoadInt64(&expCount))
	deliv := int(atomic.LoadInt64(&recvCount))
	ratio := 0.0
	if exp > 0 {
		ratio = math.Round((float64(deliv)/float64(exp))*10000) / 10000
	}
	if elapsedRun < 0.001 {
		elapsedRun = 0.001
	}

	return SwarmResult{
		Test:           "chat-swarm",
		Mode:           cfg.Mode,
		Domain:         accountDomain(accounts[0]),
		Users:          len(accounts),
		TargetRateRPS:  cfg.RateRPS,
		AchievedRPS:    round2(float64(deliv) / elapsedRun),
		DurationSec:    round2(elapsedRun),
		SentMessages:   int(atomic.LoadInt64(&sentCount)),
		ExpectedRecvs:  exp,
		DeliveredRecvs: deliv,
		SendErrors:     int(atomic.LoadInt64(&sendErrs)),
		DeliveryRatio:  ratio,
		SMTPSubmitMs:   CalcStats(smtpLats),
		TotalE2EMs:     CalcStats(allE2E),
		GroupFirstMs:   CalcStats(grpFirst),
		GroupLastMs:    CalcStats(grpLast),
		GroupSkewMs:    CalcStats(grpSkew),
		ByClass:        byClass,
		SampleErrors:   sampleErr,
	}, nil
}

func cliChatSwarm(args []string) error {
	fs := flag.NewFlagSet("chat-swarm", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain (required if -accounts omitted)")
	accountsPath := fs.String("accounts", "", "Optional account pool JSON")
	mode := fs.String("mode", "realistic", "Swarm mode: realistic | group-media | group-cascade | soak")
	users := fs.Int("users", 10, "Number of accounts to provision when -accounts is omitted")
	rate := fs.Float64("rate", 4.0, "Open-loop Poisson message rate (msgs/sec)")
	durationStr := fs.String("duration", "10s", "Active traffic duration (e.g. 10s, 5m)")
	drainStr := fs.String("drain", "8s", "Post-run IMAP delivery drain timeout")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for per-user local source IP binding")
	groupSize := fs.Int("group-size", 5, "Group member count")
	bodyBytes := fs.Int("body-bytes", 1024, "Standard text payload bytes")
	mediaBytes := fs.Int("media-bytes", 262144, "Media payload bytes (group-media / 1:1 media)")
	senders := fs.Int("senders", 6, "Simultaneous senders for group-cascade")
	csvOut := fs.String("csv-out", "", "Optional CSV path for per-message latencies")
	outPath := fs.String("out", "", "Output JSON path (default stdout)")
	if err := fs.Parse(args); err != nil {
		return err
	}

	dur, err := time.ParseDuration(*durationStr)
	if err != nil {
		return fmt.Errorf("invalid -duration: %w", err)
	}
	drain, err := time.ParseDuration(*drainStr)
	if err != nil {
		return fmt.Errorf("invalid -drain: %w", err)
	}

	ctx := context.Background()
	var accounts []chatmail.Account
	if *accountsPath != "" {
		pool, err := loadPool(*accountsPath)
		if err != nil {
			return err
		}
		accounts = pool.Accounts
	} else {
		if *domain == "" {
			return fmt.Errorf("-domain or -accounts is required")
		}
		need := *users
		if *mode == "group-media" || *mode == "group-cascade" {
			if *groupSize > need {
				need = *groupSize
			}
		}
		pool, _, err := RunProvision(ctx, *domain, need, 0, &http.Client{Timeout: 20 * time.Second})
		if err != nil {
			return err
		}
		accounts = pool.Accounts
	}

	res, err := RunChatSwarm(ctx, accounts, SwarmConfig{
		Mode:       *mode,
		RateRPS:    *rate,
		Duration:   dur,
		Drain:      drain,
		SrcCIDR:    *srcCIDR,
		GroupSize:  *groupSize,
		BodyBytes:  *bodyBytes,
		MediaBytes: *mediaBytes,
		Senders:    *senders,
		CSVOutPath: *csvOut,
	})
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

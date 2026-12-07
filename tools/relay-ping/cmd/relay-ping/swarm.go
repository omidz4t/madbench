package main

import (
	"bytes"
	"context"
	"encoding/csv"
	"encoding/binary"
	"flag"
	"fmt"
	"io"
	"math"
	"math/rand"
	"net"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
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
	Mode          string // "realistic" | "group-media" | "group-cascade" | "large-group" | "soak"
	RateRPS       float64
	Duration      time.Duration
	Drain         time.Duration
	SrcCIDR       string
	GroupSize     int
	BodyBytes     int
	MediaBytes    int
	Bg1to1Count   int
	Senders       int
	SteadyMsgs    int
	BurstSenders  int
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
	DeliveryRatio   float64                    `json:"delivery_ratio"`
	WireAvgBytes    int                        `json:"wire_avg_bytes,omitempty"`
	TotalUploadMB   float64                    `json:"total_upload_mb,omitempty"`
	TotalDownloadMB float64                    `json:"total_download_mb,omitempty"`
	ThroughputMBs   float64                    `json:"throughput_mb_s,omitempty"`
	SMTPDialAuthMs  LatencyStats               `json:"smtp_dial_auth_ms,omitempty"`
	SMTPRcptMs     LatencyStats               `json:"smtp_rcpt_ms,omitempty"`
	SMTPDataMs     LatencyStats               `json:"smtp_data_ms,omitempty"`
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

	// Pre-generate 1 Curve25519 PGP keypair per user in parallel so 100+ users start quickly.
	keys := make([]*crypto.Key, len(accounts))
	{
		keySem := make(chan struct{}, maxInt(2, runtime.NumCPU()))
		var keyWg sync.WaitGroup
		var keyErrMu sync.Mutex
		var keyErr error
		for i, acc := range accounts {
			keyWg.Add(1)
			keySem <- struct{}{}
			go func(idx int, username string) {
				defer keyWg.Done()
				defer func() { <-keySem }()
				kp, err := message.GenerateKey(username)
				if err != nil {
					keyErrMu.Lock()
					if keyErr == nil {
						keyErr = fmt.Errorf("keygen %s: %w", username, err)
					}
					keyErrMu.Unlock()
					return
				}
				pub, err := kp.Key.ToPublic()
				if err != nil {
					keyErrMu.Lock()
					if keyErr == nil {
						keyErr = fmt.Errorf("pubkey %s: %w", username, err)
					}
					keyErrMu.Unlock()
					return
				}
				keys[idx] = pub
			}(i, acc.Username)
		}
		keyWg.Wait()
		if keyErr != nil {
			return SwarmResult{}, keyErr
		}
	}

	// Tracked messages map: message-id -> *trackedMsg
	var (
		trackMu    sync.RWMutex
		tracked    = make(map[string]*trackedMsg)
		encMu      sync.Mutex
		smtpMu     sync.Mutex
		dialLats   []float64
		rcptLats   []float64
		dataLats   []float64
		smtpLats   []float64
		wireBytes       int64
		wireCount       int64
		uploadedBytes   int64
		downloadedBytes int64
		errMu           sync.Mutex
		sampleErr  []string
		sendErrs   int64
		sentCount  int64
		recvCount  int64
		expCount   int64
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
	// Throttle initial dial/login concurrency so large pools (100+ users) warm up cleanly
	// without overwhelming lazy JIT auth daemons (e.g. Chatmail doveauth).
	workerCtx, cancelWorkers := context.WithCancel(ctx)
	var workerWg sync.WaitGroup
	readyCh := make(chan error, len(accounts))
	loginSem := make(chan struct{}, 16)

	for i, acc := range accounts {
		workerWg.Add(1)
		go func(idx int, account chatmail.Account) {
			defer workerWg.Done()
			notifyCh := make(chan struct{}, 64)
			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(idx), Timeout: 20 * time.Second}
			tlsCfg := mailtransport.TLSConfig(hostOf(account.IMAPAddress), true)

			var cli *imapclient.Client
			var initErr error
			loginSem <- struct{}{}
			for attempt := 0; attempt < 3; attempt++ {
				if attempt > 0 {
					time.Sleep(time.Duration(250*attempt) * time.Millisecond)
				}
				c, err := mailtransport.DialIMAP(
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
					initErr = fmt.Errorf("imap dial %s: %w", account.Username, err)
					continue
				}
				if err := c.Login(account.Username, account.Password).Wait(); err != nil {
					_ = c.Close()
					initErr = fmt.Errorf("imap login %s: %w", account.Username, err)
					continue
				}
				if _, err := c.Select("INBOX", nil).Wait(); err != nil {
					_ = c.Close()
					initErr = fmt.Errorf("imap select %s: %w", account.Username, err)
					continue
				}
				cli = c
				initErr = nil
				break
			}
			<-loginSem
			if initErr != nil {
				readyCh <- initErr
				return
			}
			defer func() {
				_ = cli.Logout().Wait()
				_ = cli.Close()
			}()
			readyCh <- nil

			seenUIDs := make(map[imap.UID]struct{})
			fetchAndDelete := func() {
				var seqSet imap.SeqSet
				seqSet.AddRange(1, 0)
				fetchOpts := &imap.FetchOptions{
					UID:         true,
					BodySection: []*imap.FetchItemBodySection{{Peek: true}},
				}
				fetchCmd := cli.Fetch(seqSet, fetchOpts)
				var uidSet imap.UIDSet
				for {
					msg := fetchCmd.Next()
					if msg == nil {
						break
					}
					var uid imap.UID
					var headBuf [4096]byte
					var headLen int
					var bodyBytes int64
					for {
						item := msg.Next()
						if item == nil {
							break
						}
						switch d := item.(type) {
						case imapclient.FetchItemDataUID:
							uid = d.UID
						case imapclient.FetchItemDataBodySection:
							if d.Literal != nil {
								n, _ := io.ReadFull(d.Literal, headBuf[:])
								headLen = n
								bodyBytes += int64(n)
								if drained, _ := io.Copy(io.Discard, d.Literal); drained > 0 {
									bodyBytes += drained
								}
							}
						}
					}
					if uid == 0 {
						continue
					}
					if _, dup := seenUIDs[uid]; dup {
						continue
					}
					seenUIDs[uid] = struct{}{}
					uidSet.AddNum(uid)
					atomic.AddInt64(&downloadedBytes, bodyBytes)
					msgID := strings.Trim(extractHeaderValue(headBuf[:headLen], "Message-ID"), "<> ")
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
				_ = fetchCmd.Close()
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
			atomic.AddInt64(&uploadedBytes, int64(len(wire)))
			atomic.AddInt64(&sentCount, 1)
		}()
	}

	// Prebuilt-wire SMTP dispatch with granular dial/auth, RCPT TO, and DATA timings.
	dispatchPrebuilt := func(class string, senderIdx int, rcptEmails []string, msgID string, wire []byte) {
		sendWg.Add(1)
		sendSem <- struct{}{}
		go func() {
			defer sendWg.Done()
			defer func() { <-sendSem }()

			sender := accounts[senderIdx]
			atomic.AddInt64(&wireBytes, int64(len(wire)))
			atomic.AddInt64(&wireCount, 1)

			dialTimeout := 30 * time.Second
			if len(wire) > 1024*1024 {
				dialTimeout = 120 * time.Second
			}
			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(senderIdx), Timeout: dialTimeout}
			tlsCfg := mailtransport.TLSConfig(hostOf(sender.SMTPAddress), true)
			var (
				sendErr    error
				dialAuthMs float64
				rcptMs     float64
				dataMs     float64
				submitMs   float64
			)
			tm := &trackedMsg{
				id:       msgID,
				class:    class,
				expected: len(rcptEmails),
			}
			trackMu.Lock()
			tracked[msgID] = tm
			trackMu.Unlock()
			atomic.AddInt64(&expCount, int64(len(rcptEmails)))

			for attempt := 0; attempt < 3; attempt++ {
				if attempt > 0 {
					time.Sleep(time.Duration(250*attempt) * time.Millisecond)
				}
				tDial := time.Now()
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
				dialAuthMs = float64(time.Since(tDial).Microseconds()) / 1000.0

				tSub := time.Now()
				tm.mu.Lock()
				tm.scheduledAt = tSub
				tm.mu.Unlock()

				mailOpts := &smtp.MailOptions{Size: int64(len(wire))}
				if merr := c.Mail(sender.Username, mailOpts); merr != nil {
					_ = c.Close()
					sendErr = merr
					continue
				}
				tRcpt := time.Now()
				var rerr error
				for _, r := range rcptEmails {
					if err := c.Rcpt(r, nil); err != nil {
						rerr = err
						break
					}
				}
				rcptMs = float64(time.Since(tRcpt).Microseconds()) / 1000.0
				if rerr != nil {
					_ = c.Close()
					sendErr = rerr
					low := strings.ToLower(rerr.Error())
					if isRateLimitErr(rerr) || strings.Contains(low, "busy") || strings.Contains(low, "locked") || strings.Contains(low, "eof") || strings.Contains(low, "reset") {
						continue
					}
					break
				}
				tData := time.Now()
				w, werr := c.Data()
				if werr == nil {
					if _, cerr := io.Copy(w, bytes.NewReader(wire)); cerr != nil {
						werr = cerr
					} else {
						werr = w.Close()
					}
				}
				dataMs = float64(time.Since(tData).Microseconds()) / 1000.0
				if werr != nil {
					_ = c.Close()
					sendErr = werr
					low := strings.ToLower(werr.Error())
					if isRateLimitErr(werr) || strings.Contains(low, "busy") || strings.Contains(low, "locked") || strings.Contains(low, "eof") || strings.Contains(low, "reset") {
						continue
					}
					break
				}
				submitMs = float64(time.Since(tSub).Microseconds()) / 1000.0
				_ = c.Quit()
				_ = c.Close()
				sendErr = nil
				break
			}
			if sendErr != nil {
				recordSwarmErr(sendErr)
				return
			}
			tm.smtpDoneAt = time.Now()
			smtpMu.Lock()
			dialLats = append(dialLats, dialAuthMs)
			rcptLats = append(rcptLats, rcptMs)
			dataLats = append(dataLats, dataMs)
			smtpLats = append(smtpLats, submitMs)
			smtpMu.Unlock()
			atomic.AddInt64(&uploadedBytes, int64(len(wire)))
			atomic.AddInt64(&sentCount, 1)
		}()
	}

	rng := rand.New(rand.NewSource(cfg.Seed + time.Now().UnixNano()))
	tRunStart := time.Now()

	switch cfg.Mode {
	case "large-file":
		// Concurrent multi-user large-file transfer (default 20 MB raw -> ~27.3 MB armored OpenPGP/MIME):
		// Phase 1: N simultaneous distinct 1:1 20 MB uploads & downloads (default 6 pairs).
		// Phase 2: 1 sender drops a 20 MB file into a K-member active group (default 25 members, 24 concurrent downloads).
		// Continuous bg_text canary runs throughout to verify text chat latency isolation under heavy file I/O.
		fileBytes := cfg.MediaBytes
		if fileBytes < 1024 {
			fileBytes = 20_000_000
		}
		pairs := cfg.Senders
		if pairs <= 0 {
			pairs = 6
		}
		// Reserve 2 dedicated accounts for background 1:1 text canary when available.
		hasBg := len(accounts) >= 4
		availForFiles := len(accounts)
		if hasBg {
			availForFiles = len(accounts) - 2
		}
		if pairs*2 > availForFiles {
			pairs = maxInt(1, availForFiles/2)
		}
		grpSize := minInt(cfg.GroupSize, availForFiles)
		if grpSize < 2 {
			grpSize = availForFiles
		}

		// High-entropy incompressible attachment payload (matches video/photo/zip reality).
		rawFile := make([]byte, fileBytes)
		prng := rand.New(rand.NewSource(424242))
		_, _ = prng.Read(rawFile)

		type prebuiltFile struct {
			class      string
			senderIdx  int
			rcptEmails []string
			msgID      string
			wire       []byte
		}

		phase1 := make([]prebuiltFile, pairs)
		for p := 0; p < pairs; p++ {
			sIdx := p * 2
			rIdx := p*2 + 1
			encMu.Lock()
			rawID, wire, err := message.BuildEncryptedAttachmentMIME(
				accounts[sIdx].Username,
				[]string{accounts[rIdx].Username},
				fmt.Sprintf("madbench-file-1to1-%d", p+1),
				rawFile,
				[]*crypto.Key{keys[rIdx]},
			)
			encMu.Unlock()
			if err != nil {
				cancelWorkers()
				workerWg.Wait()
				return SwarmResult{}, fmt.Errorf("large-file pre-encrypt 1to1: %w", err)
			}
			phase1[p] = prebuiltFile{
				class:      "file_1to1",
				senderIdx:  sIdx,
				rcptEmails: []string{accounts[rIdx].Username},
				msgID:      strings.Trim(rawID, "<> "),
				wire:       wire,
			}
		}

		grpSender := minInt(pairs*2, grpSize-1)
		grpRcpts := make([]string, 0, grpSize-1)
		grpKeys := make([]*crypto.Key, 0, grpSize-1)
		for m := 0; m < grpSize; m++ {
			if m == grpSender {
				continue
			}
			grpRcpts = append(grpRcpts, accounts[m].Username)
			grpKeys = append(grpKeys, keys[m])
		}
		encMu.Lock()
		grpRawID, grpWire, err := message.BuildEncryptedAttachmentMIME(
			accounts[grpSender].Username,
			grpRcpts,
			"madbench-file-group",
			rawFile,
			grpKeys,
		)
		encMu.Unlock()
		rawFile = nil // release plaintext before timing starts
		if err != nil {
			cancelWorkers()
			workerWg.Wait()
			return SwarmResult{}, fmt.Errorf("large-file pre-encrypt group: %w", err)
		}
		phase2 := prebuiltFile{
			class:      "file_group",
			senderIdx:  grpSender,
			rcptEmails: grpRcpts,
			msgID:      strings.Trim(grpRawID, "<> "),
			wire:       grpWire,
		}

		// Pre-encrypt background text isolation canary messages so crypto stays outside timing.
		var bgMsgs []prebuiltFile
		if hasBg {
			bgA := len(accounts) - 2
			bgB := len(accounts) - 1
			bgPayload := string(bytes.Repeat([]byte("T"), maxInt(512, cfg.BodyBytes)))
			for i := 0; i < 12; i++ {
				sIdx, rIdx := bgA, bgB
				if i%2 == 1 {
					sIdx, rIdx = bgB, bgA
				}
				encMu.Lock()
				rawID, wire, err := message.BuildEncryptedMIME(
					accounts[sIdx].Username,
					[]string{accounts[rIdx].Username},
					fmt.Sprintf("madbench-bg-text-%d", i+1),
					bgPayload,
					[]*crypto.Key{keys[rIdx]},
				)
				encMu.Unlock()
				if err != nil {
					cancelWorkers()
					workerWg.Wait()
					return SwarmResult{}, fmt.Errorf("large-file pre-encrypt bg: %w", err)
				}
				bgMsgs = append(bgMsgs, prebuiltFile{
					class:      "bg_text",
					senderIdx:  sIdx,
					rcptEmails: []string{accounts[rIdx].Username},
					msgID:      strings.Trim(rawID, "<> "),
					wire:       wire,
				})
			}
		}

		tRunStart = time.Now()
		// Start background 1:1 text canary concurrently with Phase 1 & Phase 2.
		bgDone := make(chan struct{})
		if len(bgMsgs) > 0 {
			go func() {
				defer close(bgDone)
				for i, bm := range bgMsgs {
					if ctx.Err() != nil {
						return
					}
					dispatchPrebuilt(bm.class, bm.senderIdx, bm.rcptEmails, bm.msgID, bm.wire)
					if i+1 < len(bgMsgs) {
						select {
						case <-time.After(450 * time.Millisecond):
						case <-ctx.Done():
							return
						}
					}
				}
			}()
		} else {
			close(bgDone)
		}

		// Phase 1: fire all N 1:1 20 MB transfers simultaneously, then wait for delivery before Phase 2.
		for _, pf := range phase1 {
			dispatchPrebuilt(pf.class, pf.senderIdx, pf.rcptEmails, pf.msgID, pf.wire)
		}
		p1Deadline := time.Now().Add(cfg.Drain)
		for time.Now().Before(p1Deadline) {
			doneP1 := true
			for _, pf := range phase1 {
				trackMu.RLock()
				tm := tracked[pf.msgID]
				trackMu.RUnlock()
				if tm == nil {
					doneP1 = false
					break
				}
				tm.mu.Lock()
				got := len(tm.recvTimes)
				tm.mu.Unlock()
				if got < 1 {
					doneP1 = false
					break
				}
			}
			if doneP1 || ctx.Err() != nil {
				break
			}
			time.Sleep(150 * time.Millisecond)
		}

		// Phase 2: 20 MB large-group file drop (all K-1 members download concurrently).
		dispatchPrebuilt(phase2.class, phase2.senderIdx, phase2.rcptEmails, phase2.msgID, phase2.wire)
		<-bgDone
	case "large-group":
		// Realistic active large group (default 100 online members, 100 persistent IDLE clients):
		// Phase 1: steady mixed text (75%) + media (25%) conversation across distinct speakers.
		// Phase 2: simultaneous multi-sender reply cascade (75% text + 25% media) into the same group.
		// All messages are pre-encrypted with real per-recipient OpenPGP PKESK headers BEFORE timing starts
		// so zero client-side crypto overhead contaminates server fan-out latency.
		steadyMsgs := cfg.SteadyMsgs
		if steadyMsgs <= 0 {
			steadyMsgs = 16
		}
		burstSenders := cfg.BurstSenders
		if burstSenders <= 0 {
			burstSenders = minInt(8, cfg.GroupSize)
		}
		type prebuiltMsg struct {
			class      string
			senderIdx  int
			rcptEmails []string
			msgID      string
			wire       []byte
		}
		totalPlan := steadyMsgs + burstSenders
		planned := make([]prebuiltMsg, totalPlan)
		for i := 0; i < totalPlan; i++ {
			senderIdx := i % cfg.GroupSize
			isBurst := i >= steadyMsgs
			isMedia := (i % 4) == 3
			cls := "steady_text"
			bodyLen := cfg.BodyBytes
			if isBurst {
				cls = "burst_text"
			}
			if isMedia {
				bodyLen = cfg.MediaBytes
				if isBurst {
					cls = "burst_media"
				} else {
					cls = "steady_media"
				}
			}
			rcptEmails := make([]string, 0, cfg.GroupSize-1)
			rcptKeys := make([]*crypto.Key, 0, cfg.GroupSize-1)
			for m := 0; m < cfg.GroupSize; m++ {
				if m == senderIdx {
					continue
				}
				rcptEmails = append(rcptEmails, accounts[m].Username)
				rcptKeys = append(rcptKeys, keys[m])
			}
			payload := string(bytes.Repeat([]byte("G"), bodyLen))
			encMu.Lock()
			rawID, wire, err := message.BuildEncryptedMIME(
				accounts[senderIdx].Username,
				rcptEmails,
				fmt.Sprintf("madbench-lg-%s-%d", cls, i+1),
				payload,
				rcptKeys,
			)
			encMu.Unlock()
			if err != nil {
				cancelWorkers()
				workerWg.Wait()
				return SwarmResult{}, fmt.Errorf("large-group pre-encrypt: %w", err)
			}
			planned[i] = prebuiltMsg{
				class:      cls,
				senderIdx:  senderIdx,
				rcptEmails: rcptEmails,
				msgID:      strings.Trim(rawID, "<> "),
				wire:       wire,
			}
		}

		// Reset run start strictly after pre-encryption so throughput/duration reflect pure server work.
		tRunStart = time.Now()
		paceInterval := time.Duration(float64(time.Second) / cfg.RateRPS)
		if paceInterval < 50*time.Millisecond {
			paceInterval = 50 * time.Millisecond
		}
		// Phase 1: steady group conversation
		for i := 0; i < steadyMsgs; i++ {
			if ctx.Err() != nil {
				break
			}
			p := planned[i]
			dispatchPrebuilt(p.class, p.senderIdx, p.rcptEmails, p.msgID, p.wire)
			if i+1 < steadyMsgs {
				select {
				case <-time.After(paceInterval):
				case <-ctx.Done():
				}
			}
		}
		// Short pause before simultaneous burst so steady phase settles cleanly
		select {
		case <-time.After(1500 * time.Millisecond):
		case <-ctx.Done():
		}
		// Phase 2: simultaneous multi-sender reply burst
		for i := steadyMsgs; i < totalPlan; i++ {
			if ctx.Err() != nil {
				break
			}
			p := planned[i]
			dispatchPrebuilt(p.class, p.senderIdx, p.rcptEmails, p.msgID, p.wire)
		}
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
	elapsedTotal := time.Since(tRunStart).Seconds()
	if elapsedTotal < 0.001 {
		elapsedTotal = 0.001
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

	avgWire := 0
	if wc := atomic.LoadInt64(&wireCount); wc > 0 {
		avgWire = int(atomic.LoadInt64(&wireBytes) / wc)
	}

	upMB := round2(float64(atomic.LoadInt64(&uploadedBytes)) / (1024.0 * 1024.0))
	downMB := round2(float64(atomic.LoadInt64(&downloadedBytes)) / (1024.0 * 1024.0))
	tputMBs := round2((upMB + downMB) / elapsedTotal)

	return SwarmResult{
		Test:            "chat-swarm",
		Mode:            cfg.Mode,
		Domain:          accountDomain(accounts[0]),
		Users:           len(accounts),
		TargetRateRPS:   cfg.RateRPS,
		AchievedRPS:     round2(float64(deliv) / elapsedRun),
		DurationSec:     round2(elapsedTotal),
		SentMessages:    int(atomic.LoadInt64(&sentCount)),
		ExpectedRecvs:   exp,
		DeliveredRecvs:  deliv,
		SendErrors:      int(atomic.LoadInt64(&sendErrs)),
		DeliveryRatio:   ratio,
		WireAvgBytes:    avgWire,
		TotalUploadMB:   upMB,
		TotalDownloadMB: downMB,
		ThroughputMBs:   tputMBs,
		SMTPDialAuthMs:  CalcStats(dialLats),
		SMTPRcptMs:     CalcStats(rcptLats),
		SMTPDataMs:     CalcStats(dataLats),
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
	mode := fs.String("mode", "realistic", "Swarm mode: realistic | group-media | group-cascade | large-group | large-file | soak")
	users := fs.Int("users", 10, "Number of accounts to provision when -accounts is omitted")
	rate := fs.Float64("rate", 4.0, "Open-loop Poisson message rate (msgs/sec)")
	durationStr := fs.String("duration", "10s", "Active traffic duration (e.g. 10s, 5m)")
	drainStr := fs.String("drain", "8s", "Post-run IMAP delivery drain timeout")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for per-user local source IP binding")
	groupSize := fs.Int("group-size", 5, "Group member count")
	bodyBytes := fs.Int("body-bytes", 1024, "Standard text payload bytes")
	mediaBytes := fs.Int("media-bytes", 262144, "Media payload bytes (group-media / 1:1 media)")
	senders := fs.Int("senders", 6, "Simultaneous senders for group-cascade")
	steadyMsgs := fs.Int("steady-msgs", 16, "Steady conversation messages for large-group mode")
	burstSenders := fs.Int("burst-senders", 8, "Simultaneous burst senders for large-group mode")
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
		if *mode == "group-media" || *mode == "group-cascade" || *mode == "large-group" || *mode == "large-file" {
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
		Mode:         *mode,
		RateRPS:      *rate,
		Duration:     dur,
		Drain:        drain,
		SrcCIDR:      *srcCIDR,
		GroupSize:    *groupSize,
		BodyBytes:    *bodyBytes,
		MediaBytes:   *mediaBytes,
		Senders:      *senders,
		SteadyMsgs:   *steadyMsgs,
		BurstSenders: *burstSenders,
		CSVOutPath:   *csvOut,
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

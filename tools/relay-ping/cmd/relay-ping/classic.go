package main

import (
	"bytes"
	"context"
	"flag"
	"fmt"
	"math"
	"net/http"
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

// RunProvisionParallel provisions N accounts concurrently (used for test setup pools).
func RunProvisionParallel(ctx context.Context, domain string, count, concurrency int) ([]chatmail.Account, error) {
	if count <= 0 {
		return nil, fmt.Errorf("count must be > 0")
	}
	if concurrency <= 0 {
		concurrency = 12
	}
	if concurrency > count {
		concurrency = count
	}
	client := &http.Client{
		Timeout: 25 * time.Second,
		Transport: &http.Transport{
			MaxIdleConns:        concurrency * 2,
			MaxIdleConnsPerHost: concurrency * 2,
		},
	}
	accounts := make([]chatmail.Account, 0, count)
	var (
		mu      sync.Mutex
		wg      sync.WaitGroup
		sem     = make(chan struct{}, concurrency)
		lastErr error
	)
	for i := 0; i < count; i++ {
		wg.Add(1)
		sem <- struct{}{}
		go func() {
			defer wg.Done()
			defer func() { <-sem }()
			for attempt := 0; attempt < 3; attempt++ {
				acc, err := chatmail.FetchAccountForDomain(ctx, domain, client)
				if err != nil {
					mu.Lock()
					lastErr = err
					mu.Unlock()
					time.Sleep(time.Duration(100*(attempt+1)) * time.Millisecond)
					continue
				}
				if ms, err := chatmail.ResolveMailSettings(acc, domain); err == nil {
					acc.SMTPAddress = ms.SMTPAddr
					acc.IMAPAddress = ms.IMAPAddr
					acc.SMTPSecurity = ms.SMTPSecurity
					acc.IMAPSecurity = ms.IMAPSecurity
					acc.InsecureTLS = ms.InsecureTLS
				}
				mu.Lock()
				accounts = append(accounts, acc)
				mu.Unlock()
				return
			}
		}()
	}
	wg.Wait()
	if len(accounts) < count {
		return accounts, fmt.Errorf("provisioned %d/%d accounts (last err: %v)", len(accounts), count, lastErr)
	}
	return accounts, nil
}

// ---------- 04a/b/c: stress (W concurrent worker pairs, M total E2E messages, <=8/sender fair for cmdeploy) ----------

type StressResult struct {
	Test              string       `json:"test"`
	Domain            string       `json:"domain"`
	Workers           int          `json:"workers"`
	AccountPairs      int          `json:"account_pairs"`
	TargetMessages    int          `json:"target_messages"`
	SentMessages      int          `json:"sent_messages"`
	Delivered         int          `json:"delivered"`
	SendErrors        int          `json:"send_errors"`
	RateLimited       int          `json:"rate_limited"`
	DurationSec       float64      `json:"duration_sec"`
	ThroughputE2EPerS float64      `json:"throughput_e2e_per_s"`
	TotalE2EMs        LatencyStats `json:"total_e2e_ms"`
	SampleErrors      []string     `json:"sample_errors,omitempty"`
}

func isRateLimitErr(err error) bool {
	if err == nil {
		return false
	}
	s := strings.ToLower(err.Error())
	return strings.Contains(s, "450") || strings.Contains(s, "451") ||
		strings.Contains(s, "452") || strings.Contains(s, "421") ||
		strings.Contains(s, "rate") || strings.Contains(s, "too many") ||
		strings.Contains(s, "limit")
}

func RunStress(ctx context.Context, accounts []chatmail.Account, workers, totalMsgs, bodyBytes int, srcCIDR string) (StressResult, error) {
	if len(accounts) < 2 {
		return StressResult{}, fmt.Errorf("stress requires at least 2 accounts")
	}
	if workers <= 0 {
		workers = 10
	}
	pairs := len(accounts) / 2
	if workers > pairs {
		workers = pairs
	}
	if totalMsgs < pairs {
		totalMsgs = pairs
	}
	if bodyBytes <= 0 {
		bodyBytes = 512
	}
	ipPool, err := newCIDRIPPool(srcCIDR)
	if err != nil {
		return StressResult{}, err
	}

	// Pre-generate 1 PGP keypair per receiver account
	recvKeys := make([]*crypto.Key, pairs)
	for p := 0; p < pairs; p++ {
		kp, err := message.GenerateKey(accounts[p*2+1].Username)
		if err != nil {
			return StressResult{}, err
		}
		pub, err := kp.Key.ToPublic()
		if err != nil {
			return StressResult{}, err
		}
		recvKeys[p] = pub
	}

	perPair := totalMsgs / pairs
	rem := totalMsgs % pairs

	// Pre-connect all P IMAP receivers + SMTP senders before timing starts so TLS handshakes
	// and lazy doveauth registration never skew E2E throughput.
	type preparedPair struct {
		idx      int
		nMsgs    int
		sender   chatmail.Account
		rcpt     chatmail.Account
		rcptKey  *crypto.Key
		opts     *mailtransport.DialOptions
		imapCli  *imapclient.Client
		notifyCh chan struct{}
		smtpCli  *mailtransport.SMTPClientWrapper
	}

	prepSem := make(chan struct{}, minInt(32, pairs))
	prepared := make([]*preparedPair, pairs)
	var (
		prepWg    sync.WaitGroup
		latMu     sync.Mutex
		allLats   []float64
		errMu     sync.Mutex
		sampleErr []string
		sentCnt   int64
		delivCnt  int64
		errCnt    int64
		rlCnt     int64
	)

	recordErr := func(e error) {
		if e == nil {
			return
		}
		atomic.AddInt64(&errCnt, 1)
		if isRateLimitErr(e) {
			atomic.AddInt64(&rlCnt, 1)
		}
		errMu.Lock()
		if len(sampleErr) < 6 {
			sampleErr = append(sampleErr, e.Error())
		}
		errMu.Unlock()
	}

	for p := 0; p < pairs; p++ {
		cnt := perPair
		if p < rem {
			cnt++
		}
		prepWg.Add(1)
		prepSem <- struct{}{}
		go func(pIdx, nMsgs int) {
			defer prepWg.Done()
			defer func() { <-prepSem }()
			sender := accounts[pIdx*2]
			rcpt := accounts[pIdx*2+1]
			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(pIdx), Timeout: 25 * time.Second}
			notifyCh := make(chan struct{}, 64)
			imapTLS := mailtransport.TLSConfig(hostOf(rcpt.IMAPAddress), true)
			imapCli, ierr := mailtransport.DialIMAP(ctx, rcpt.IMAPAddress, rcpt.IMAPSecurity, nil, imapTLS, opts, func(o *imapclient.Options) {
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
			})
			if ierr != nil {
				recordErr(fmt.Errorf("p%d imap dial: %w", pIdx, ierr))
				return
			}
			if lerr := imapCli.Login(rcpt.Username, rcpt.Password).Wait(); lerr != nil {
				_ = imapCli.Close()
				recordErr(fmt.Errorf("p%d imap login: %w", pIdx, lerr))
				return
			}
			if _, serr := imapCli.Select("INBOX", nil).Wait(); serr != nil {
				_ = imapCli.Close()
				recordErr(fmt.Errorf("p%d imap select: %w", pIdx, serr))
				return
			}
			smtpTLS := mailtransport.TLSConfig(hostOf(sender.SMTPAddress), true)
			sc, derr := mailtransport.DialSMTP(ctx, sender.SMTPAddress, sender.SMTPSecurity, smtpTLS, opts)
			if derr != nil {
				_ = imapCli.Close()
				recordErr(fmt.Errorf("p%d smtp dial: %w", pIdx, derr))
				return
			}
			if aerr := sc.Auth(sasl.NewPlainClient("", sender.Username, sender.Password)); aerr != nil {
				_ = sc.Close()
				_ = imapCli.Close()
				recordErr(fmt.Errorf("p%d smtp auth: %w", pIdx, aerr))
				return
			}
			prepared[pIdx] = &preparedPair{
				idx:      pIdx,
				nMsgs:    nMsgs,
				sender:   sender,
				rcpt:     rcpt,
				rcptKey:  recvKeys[pIdx],
				opts:     opts,
				imapCli:  imapCli,
				notifyCh: notifyCh,
				smtpCli:  &mailtransport.SMTPClientWrapper{Client: sc},
			}
		}(p, cnt)
	}
	prepWg.Wait()

	payload := string(bytes.Repeat([]byte("S"), bodyBytes))
	workSem := make(chan struct{}, workers)
	var wg sync.WaitGroup

	// Timed execution window starts AFTER all connections & mailboxes are ready.
	tStart := time.Now()
	for _, pp := range prepared {
		if pp == nil {
			continue
		}
		wg.Add(1)
		workSem <- struct{}{}
		go func(pair *preparedPair) {
			defer wg.Done()
			defer func() { <-workSem }()
			defer func() {
				_ = pair.imapCli.Logout().Wait()
				_ = pair.imapCli.Close()
				if pair.smtpCli != nil {
					_ = pair.smtpCli.Client.Quit()
					_ = pair.smtpCli.Client.Close()
				}
			}()

			var localLats []float64
			sentTimes := make(map[string]time.Time, pair.nMsgs)
			var stMu sync.Mutex
			recvDone := make(chan struct{})
			stopRecv := make(chan struct{})
			go func() {
				defer close(recvDone)
				seen := make(map[imap.UID]struct{})
				drain := func() int {
					var seq imap.SeqSet
					seq.AddRange(1, 0)
					msgs, ferr := pair.imapCli.Fetch(seq, &imap.FetchOptions{
						UID:         true,
						BodySection: []*imap.FetchItemBodySection{{Peek: true}},
					}).Collect()
					if ferr != nil || len(msgs) == 0 {
						return 0
					}
					var uids imap.UIDSet
					got := 0
					for _, m := range msgs {
						if _, dup := seen[m.UID]; dup {
							continue
						}
						seen[m.UID] = struct{}{}
						uids.AddNum(m.UID)
						got++
						var raw []byte
						for _, b := range m.BodySection {
							raw = b.Bytes
							break
						}
						mid := strings.Trim(extractHeaderValue(raw, "Message-ID"), "<> ")
						stMu.Lock()
						t0, ok := sentTimes[mid]
						if ok {
							delete(sentTimes, mid)
							localLats = append(localLats, float64(time.Since(t0).Microseconds())/1000.0)
							atomic.AddInt64(&delivCnt, 1)
						}
						stMu.Unlock()
					}
					if len(uids) > 0 {
						_ = pair.imapCli.Store(uids, &imap.StoreFlags{
							Op:     imap.StoreFlagsAdd,
							Silent: true,
							Flags:  []imap.Flag{imap.FlagDeleted},
						}, nil).Close()
						_ = pair.imapCli.Expunge().Close()
					}
					return got
				}
				for {
					idle, ierr := pair.imapCli.Idle()
					if ierr != nil {
						return
					}
					select {
					case <-pair.notifyCh:
						_ = idle.Close()
						drain()
					case <-time.After(350 * time.Millisecond):
						_ = idle.Close()
						drain()
					case <-stopRecv:
						_ = idle.Close()
						drain()
						return
					}
				}
			}()

			smtpTLS := mailtransport.TLSConfig(hostOf(pair.sender.SMTPAddress), true)
			redialSMTP := func() (*mailtransport.SMTPClientWrapper, error) {
				c, derr := mailtransport.DialSMTP(ctx, pair.sender.SMTPAddress, pair.sender.SMTPSecurity, smtpTLS, pair.opts)
				if derr != nil {
					return nil, derr
				}
				if aerr := c.Auth(sasl.NewPlainClient("", pair.sender.Username, pair.sender.Password)); aerr != nil {
					_ = c.Close()
					return nil, aerr
				}
				return &mailtransport.SMTPClientWrapper{Client: c}, nil
			}

			for i := 0; i < pair.nMsgs; i++ {
				if ctx.Err() != nil {
					break
				}
				rawMid, wire, berr := message.BuildEncryptedMIME(
					pair.sender.Username,
					[]string{pair.rcpt.Username},
					fmt.Sprintf("stress-%d-%d", pair.idx, i),
					payload,
					[]*crypto.Key{pair.rcptKey},
				)
				if berr != nil {
					recordErr(berr)
					continue
				}
				mid := strings.Trim(rawMid, "<> ")
				stMu.Lock()
				sentTimes[mid] = time.Now()
				stMu.Unlock()

				serr := pair.smtpCli.Client.SendMail(pair.sender.Username, []string{pair.rcpt.Username}, bytes.NewReader(wire))
				if serr != nil && !isRateLimitErr(serr) {
					_ = pair.smtpCli.Client.Close()
					if newCli, rerr := redialSMTP(); rerr == nil {
						pair.smtpCli = newCli
						serr = pair.smtpCli.Client.SendMail(pair.sender.Username, []string{pair.rcpt.Username}, bytes.NewReader(wire))
					}
				}
				if serr != nil {
					stMu.Lock()
					delete(sentTimes, mid)
					stMu.Unlock()
					recordErr(serr)
					if isRateLimitErr(serr) {
						break
					}
					continue
				}
				atomic.AddInt64(&sentCnt, 1)
			}

			deadline := time.Now().Add(15 * time.Second)
			for time.Now().Before(deadline) {
				stMu.Lock()
				remaining := len(sentTimes)
				stMu.Unlock()
				if remaining == 0 {
					break
				}
				time.Sleep(80 * time.Millisecond)
			}
			close(stopRecv)
			<-recvDone

			latMu.Lock()
			allLats = append(allLats, localLats...)
			latMu.Unlock()
		}(pp)
	}
	wg.Wait()
	elapsed := math.Max(0.001, time.Since(tStart).Seconds())
	deliv := int(atomic.LoadInt64(&delivCnt))

	return StressResult{
		Test:              "stress",
		Domain:            accountDomain(accounts[0]),
		Workers:           workers,
		AccountPairs:      pairs,
		TargetMessages:    totalMsgs,
		SentMessages:      int(atomic.LoadInt64(&sentCnt)),
		Delivered:         deliv,
		SendErrors:        int(atomic.LoadInt64(&errCnt)),
		RateLimited:       int(atomic.LoadInt64(&rlCnt)),
		DurationSec:       round2(elapsed),
		ThroughputE2EPerS: round2(float64(deliv) / elapsed),
		TotalE2EMs:        CalcStats(allLats),
		SampleErrors:      sampleErr,
	}, nil
}

// ---------- 04e: max-throughput (stepped multi-client scaling curve, fair <=8/sender) ----------

type ThroughputWave struct {
	Workers           int          `json:"workers"`
	TargetMessages    int          `json:"target_messages"`
	SentMessages      int          `json:"sent_messages"`
	Delivered         int          `json:"delivered"`
	DeliveryRatio     float64      `json:"delivery_ratio"`
	SendErrors        int          `json:"send_errors"`
	RateLimited       int          `json:"rate_limited"`
	DurationSec       float64      `json:"duration_sec"`
	ThroughputE2EPerS float64      `json:"throughput_e2e_per_s"`
	TotalE2EMs        LatencyStats `json:"total_e2e_ms"`
}

type MaxThroughputResult struct {
	Test             string           `json:"test"`
	Domain           string           `json:"domain"`
	MsgsPerSender    int              `json:"msgs_per_sender"`
	TotalDelivered   int              `json:"total_delivered"`
	TotalRateLimited int              `json:"total_rate_limited"`
	PeakE2EPerS      float64          `json:"peak_e2e_per_s"`
	SLOMaxE2EPerS    float64          `json:"slo_max_e2e_per_s"`
	Waves            []ThroughputWave `json:"waves"`
}

func RunMaxThroughput(ctx context.Context, accounts []chatmail.Account, steps []int, msgsPerSender, bodyBytes int, srcCIDR string) (MaxThroughputResult, error) {
	if len(steps) == 0 {
		steps = []int{10, 25, 50, 75}
	}
	if msgsPerSender <= 0 {
		msgsPerSender = 8
	}
	var (
		waves    []ThroughputWave
		peak     float64
		sloMax   float64
		totDeliv int
		totRL    int
		offset   int
	)
	for _, w := range steps {
		need := w * 2
		if offset+need > len(accounts) {
			break
		}
		slice := accounts[offset : offset+need]
		offset += need
		st, err := RunStress(ctx, slice, w, w*msgsPerSender, bodyBytes, srcCIDR)
		if err != nil {
			return MaxThroughputResult{}, err
		}
		ratio := 0.0
		if st.TargetMessages > 0 {
			ratio = round2(float64(st.Delivered) / float64(st.TargetMessages))
		}
		wave := ThroughputWave{
			Workers:           w,
			TargetMessages:    st.TargetMessages,
			SentMessages:      st.SentMessages,
			Delivered:         st.Delivered,
			DeliveryRatio:     ratio,
			SendErrors:        st.SendErrors,
			RateLimited:       st.RateLimited,
			DurationSec:       st.DurationSec,
			ThroughputE2EPerS: st.ThroughputE2EPerS,
			TotalE2EMs:        st.TotalE2EMs,
		}
		waves = append(waves, wave)
		totDeliv += st.Delivered
		totRL += st.RateLimited
		if st.ThroughputE2EPerS > peak {
			peak = st.ThroughputE2EPerS
		}
		if st.TotalE2EMs.P95Ms <= 500.0 && ratio >= 0.99 && st.ThroughputE2EPerS > sloMax {
			sloMax = st.ThroughputE2EPerS
		}
	}
	if sloMax == 0 && peak > 0 {
		// Fall back to lowest-latency passing wave if all exceeded 500ms p95
		for _, w := range waves {
			if w.DeliveryRatio >= 0.95 && w.ThroughputE2EPerS > sloMax {
				sloMax = w.ThroughputE2EPerS
			}
		}
	}
	return MaxThroughputResult{
		Test:             "max-throughput",
		Domain:           accountDomain(accounts[0]),
		MsgsPerSender:    msgsPerSender,
		TotalDelivered:   totDeliv,
		TotalRateLimited: totRL,
		PeakE2EPerS:      round2(peak),
		SLOMaxE2EPerS:    round2(sloMax),
		Waves:            waves,
	}, nil
}

// ---------- 04d: single-sender burst (4 workers, 1 sender account, D seconds) ----------

type BurstResult struct {
	Test         string       `json:"test"`
	Domain       string       `json:"domain"`
	Workers      int          `json:"workers"`
	DurationSec  float64      `json:"duration_sec"`
	SentMessages int          `json:"sent_messages"`
	SendErrors   int          `json:"send_errors"`
	RateLimited  int          `json:"rate_limited"`
	ThroughputS  float64      `json:"throughput_msg_per_s"`
	SMTPSubmitMs LatencyStats `json:"smtp_submit_ms"`
	SampleErrors []string     `json:"sample_errors,omitempty"`
}

func RunSingleSenderBurst(ctx context.Context, sender, rcpt chatmail.Account, workers int, dur time.Duration, bodyBytes int, localIP string) (BurstResult, error) {
	if workers <= 0 {
		workers = 4
	}
	if dur <= 0 {
		dur = 15 * time.Second
	}
	if bodyBytes <= 0 {
		bodyBytes = 512
	}
	kp, err := message.GenerateKey(rcpt.Username)
	if err != nil {
		return BurstResult{}, err
	}
	rcptPub, err := kp.Key.ToPublic()
	if err != nil {
		return BurstResult{}, err
	}
	payload := string(bytes.Repeat([]byte("B"), bodyBytes))
	baseMid, baseWire, err := message.BuildEncryptedMIME(sender.Username, []string{rcpt.Username}, "burst", payload, []*crypto.Key{rcptPub})
	if err != nil {
		return BurstResult{}, err
	}
	baseMidBytes := []byte(baseMid)
	dom := accountDomain(sender)
	var seqGen int64

	var (
		wg        sync.WaitGroup
		latMu     sync.Mutex
		lats      []float64
		errMu     sync.Mutex
		sampleErr []string
		sentCnt   int64
		errCnt    int64
		rlCnt     int64
	)

	tStart := time.Now()
	deadline := tStart.Add(dur)
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			opts := &mailtransport.DialOptions{LocalIP: localIP, Timeout: 15 * time.Second}
			tlsCfg := mailtransport.TLSConfig(hostOf(sender.SMTPAddress), true)
			dial := func() (*mailtransport.SMTPClientWrapper, error) {
				c, derr := mailtransport.DialSMTP(ctx, sender.SMTPAddress, sender.SMTPSecurity, tlsCfg, opts)
				if derr != nil {
					return nil, derr
				}
				if aerr := c.Auth(sasl.NewPlainClient("", sender.Username, sender.Password)); aerr != nil {
					_ = c.Close()
					return nil, aerr
				}
				return &mailtransport.SMTPClientWrapper{Client: c}, nil
			}
			cli, derr := dial()
			if derr != nil {
				atomic.AddInt64(&errCnt, 1)
				return
			}
			defer func() {
				if cli != nil {
					_ = cli.Client.Quit()
					_ = cli.Client.Close()
				}
			}()
			for time.Now().Before(deadline) && ctx.Err() == nil {
				seq := atomic.AddInt64(&seqGen, 1)
				uniqMid := []byte(fmt.Sprintf("<burst-%d-%d@%s>", seq, time.Now().UnixNano(), dom))
				wire := bytes.Replace(baseWire, baseMidBytes, uniqMid, 1)
				t0 := time.Now()
				serr := cli.Client.SendMail(sender.Username, []string{rcpt.Username}, bytes.NewReader(wire))
				if serr != nil {
					atomic.AddInt64(&errCnt, 1)
					if isRateLimitErr(serr) {
						atomic.AddInt64(&rlCnt, 1)
						errMu.Lock()
						if len(sampleErr) < 5 {
							sampleErr = append(sampleErr, serr.Error())
						}
						errMu.Unlock()
						time.Sleep(500 * time.Millisecond)
						continue
					}
					_ = cli.Client.Close()
					if nc, rerr := dial(); rerr == nil {
						cli = nc
					} else {
						return
					}
					continue
				}
				ms := float64(time.Since(t0).Microseconds()) / 1000.0
				latMu.Lock()
				lats = append(lats, ms)
				latMu.Unlock()
				atomic.AddInt64(&sentCnt, 1)
			}
		}()
	}
	wg.Wait()
	elapsed := math.Max(0.001, time.Since(tStart).Seconds())
	sent := int(atomic.LoadInt64(&sentCnt))
	return BurstResult{
		Test:         "single-sender-burst",
		Domain:       accountDomain(sender),
		Workers:      workers,
		DurationSec:  round2(elapsed),
		SentMessages: sent,
		SendErrors:   int(atomic.LoadInt64(&errCnt)),
		RateLimited:  int(atomic.LoadInt64(&rlCnt)),
		ThroughputS:  round2(float64(sent) / elapsed),
		SMTPSubmitMs: CalcStats(lats),
		SampleErrors: sampleErr,
	}, nil
}

// ---------- 06a + 06b: fan-in (S senders -> 1 INBOX) + raw IMAP retrieve & leak check ----------

type FanInResult struct {
	Test             string       `json:"test"`
	Domain           string       `json:"domain"`
	Senders          int          `json:"senders"`
	TargetMessages   int          `json:"target_messages"`
	SentMessages     int          `json:"sent_messages"`
	SendErrors       int          `json:"send_errors"`
	SendDurationSec  float64      `json:"send_duration_sec"`
	SendRatePerS     float64      `json:"send_rate_per_s"`
	DrainSec         float64      `json:"drain_sec"`
	InboxBeforeFetch int          `json:"inbox_before_fetch"`
	Fetched          int          `json:"fetched"`
	RemainingLeaked  int          `json:"remaining_leaked"`
	RetrieveSec      float64      `json:"retrieve_sec"`
	RetrieveRatePerS float64      `json:"retrieve_rate_per_s"`
	SMTPSubmitMs     LatencyStats `json:"smtp_submit_ms"`
	SampleErrors     []string     `json:"sample_errors,omitempty"`
}

func RunFanInAndRetrieve(ctx context.Context, accounts []chatmail.Account, totalMsgs, bodyBytes int, srcCIDR string) (FanInResult, error) {
	if len(accounts) < 2 {
		return FanInResult{}, fmt.Errorf("fan-in requires at least 2 accounts")
	}
	ipPool, err := newCIDRIPPool(srcCIDR)
	if err != nil {
		return FanInResult{}, err
	}
	rcpt := accounts[0]
	senders := accounts[1:]

	// Pre-authenticate receiver via IMAP so relays with lazy first-login account creation
	// (e.g. Chatmail doveauth) initialize the INBOX BEFORE fan-in deliveries begin!
	cntOpts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(len(senders) + 1), Timeout: 25 * time.Second}
	if _, perr := RunInboxCount(ctx, rcpt, cntOpts); perr != nil {
		return FanInResult{}, fmt.Errorf("pre-init receiver inbox: %w", perr)
	}

	kp, err := message.GenerateKey(rcpt.Username)
	if err != nil {
		return FanInResult{}, err
	}
	rcptPub, err := kp.Key.ToPublic()
	if err != nil {
		return FanInResult{}, err
	}
	if bodyBytes <= 0 {
		bodyBytes = 512
	}
	payload := string(bytes.Repeat([]byte("F"), bodyBytes))
	dom := accountDomain(rcpt)

	perSender := totalMsgs / len(senders)
	rem := totalMsgs % len(senders)
	var (
		wg        sync.WaitGroup
		sem       = make(chan struct{}, minInt(40, len(senders)))
		encMu     sync.Mutex
		latMu     sync.Mutex
		lats      []float64
		errMu     sync.Mutex
		sampleErr []string
		sentCnt   int64
		errCnt    int64
		seqGen    int64
	)
	recordErr := func(e error, n int) {
		atomic.AddInt64(&errCnt, int64(n))
		errMu.Lock()
		if len(sampleErr) < 6 {
			sampleErr = append(sampleErr, e.Error())
		}
		errMu.Unlock()
	}

	tSend := time.Now()
	for idx, s := range senders {
		cnt := perSender
		if idx < rem {
			cnt++
		}
		if cnt == 0 {
			continue
		}
		wg.Add(1)
		sem <- struct{}{}
		go func(sIdx int, acc chatmail.Account, n int) {
			defer wg.Done()
			defer func() { <-sem }()

			// Build per-sender PGP/MIME template so Header From matches authenticated MAIL FROM (required by Chatmail filtermail)
			encMu.Lock()
			baseMid, baseWire, berr := message.BuildEncryptedMIME(acc.Username, []string{rcpt.Username}, "fanin", payload, []*crypto.Key{rcptPub})
			encMu.Unlock()
			if berr != nil {
				recordErr(berr, n)
				return
			}
			baseMidBytes := []byte(baseMid)

			opts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(sIdx), Timeout: 20 * time.Second}
			tlsCfg := mailtransport.TLSConfig(hostOf(acc.SMTPAddress), true)
			cli, derr := mailtransport.DialSMTP(ctx, acc.SMTPAddress, acc.SMTPSecurity, tlsCfg, opts)
			if derr != nil {
				recordErr(derr, n)
				return
			}
			defer func() {
				_ = cli.Quit()
				_ = cli.Close()
			}()
			if aerr := cli.Auth(sasl.NewPlainClient("", acc.Username, acc.Password)); aerr != nil {
				recordErr(aerr, n)
				return
			}
			for i := 0; i < n; i++ {
				seq := atomic.AddInt64(&seqGen, 1)
				uniqMid := []byte(fmt.Sprintf("<fanin-%d-%d@%s>", sIdx, seq, dom))
				wire := bytes.Replace(baseWire, baseMidBytes, uniqMid, 1)
				t0 := time.Now()
				if serr := cli.SendMail(acc.Username, []string{rcpt.Username}, bytes.NewReader(wire)); serr != nil {
					recordErr(serr, 1)
					continue
				}
				ms := float64(time.Since(t0).Microseconds()) / 1000.0
				latMu.Lock()
				lats = append(lats, ms)
				latMu.Unlock()
				atomic.AddInt64(&sentCnt, 1)
			}
		}(idx, s, cnt)
	}
	wg.Wait()
	sendSec := math.Max(0.001, time.Since(tSend).Seconds())
	sent := int(atomic.LoadInt64(&sentCnt))

	// Wait for server local LMTP queue to drain into receiver's INBOX (up to 90s for 1k+ fan-in)
	tDrain := time.Now()
	drainDeadline := tDrain.Add(90 * time.Second)
	beforeFetch := 0
	for time.Now().Before(drainDeadline) {
		cntRes, cerr := RunInboxCount(ctx, rcpt, cntOpts)
		if cerr == nil {
			beforeFetch = int(cntRes.Exists)
			if beforeFetch >= sent {
				break
			}
		}
		time.Sleep(400 * time.Millisecond)
	}
	drainSec := round2(time.Since(tDrain).Seconds())

	// 06b: Raw IMAP Retrieve + Delete + Leak Audit
	retOpts := &mailtransport.DialOptions{LocalIP: ipPool.ipFor(len(senders) + 2), Timeout: 60 * time.Second}
	retRes, rerr := RunIMAPRetrieve(ctx, rcpt, 500, 50, true, retOpts)
	if rerr != nil {
		return FanInResult{}, fmt.Errorf("imap-retrieve after fan-in: %w", rerr)
	}
	retSec := math.Max(0.001, retRes.TotalRetrieveMs/1000.0)
	return FanInResult{
		Test:             "fan-in",
		Domain:           dom,
		Senders:          len(senders),
		TargetMessages:   totalMsgs,
		SentMessages:     sent,
		SendErrors:       int(atomic.LoadInt64(&errCnt)),
		SendDurationSec:  round2(sendSec),
		SendRatePerS:     round2(float64(sent) / sendSec),
		DrainSec:         drainSec,
		InboxBeforeFetch: beforeFetch,
		Fetched:          retRes.BodiesFetched,
		RemainingLeaked:  int(retRes.RemainingAfterDelete),
		RetrieveSec:      round2(retSec),
		RetrieveRatePerS: retRes.OverallRetrieveMps,
		SMTPSubmitMs:     CalcStats(lats),
		SampleErrors:     sampleErr,
	}, nil
}

// ---------- CLI wrappers ----------

func cliStress(args []string) error {
	fs := flag.NewFlagSet("stress", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain")
	accountsPath := fs.String("accounts", "", "Optional account pool JSON")
	workers := fs.Int("workers", 10, "Number of concurrent worker goroutines")
	messages := fs.Int("messages", 200, "Total messages across all workers")
	maxPerSender := fs.Int("max-per-sender", 8, "Max messages per sender account (keeps cmdeploy below burst cap)")
	bodyBytes := fs.Int("body-bytes", 512, "Plaintext payload bytes")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for per-worker local source IP binding")
	outPath := fs.String("out", "", "Output JSON path")
	if err := fs.Parse(args); err != nil {
		return err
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
		neededPairs := *workers
		if *maxPerSender > 0 {
			byRate := (*messages + *maxPerSender - 1) / *maxPerSender
			if byRate > neededPairs {
				neededPairs = byRate
			}
		}
		accs, err := RunProvisionParallel(ctx, *domain, neededPairs*2, 12)
		if err != nil {
			return err
		}
		accounts = accs
	}
	res, err := RunStress(ctx, accounts, *workers, *messages, *bodyBytes, *srcCIDR)
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

func cliMaxThroughput(args []string) error {
	fs := flag.NewFlagSet("max-throughput", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain")
	stepsStr := fs.String("steps", "10,25,50,75", "Comma-separated concurrent worker waves")
	msgsPerSender := fs.Int("msgs-per-sender", 8, "Messages per sender per wave (<=8 avoids cmdeploy per-user RL)")
	bodyBytes := fs.Int("body-bytes", 512, "Plaintext payload bytes")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for multi-IP source binding")
	outPath := fs.String("out", "", "Output JSON path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *domain == "" {
		return fmt.Errorf("-domain is required")
	}
	steps, err := parseIntCSV(*stepsStr)
	if err != nil {
		return err
	}
	totalPairs := 0
	for _, s := range steps {
		totalPairs += s
	}
	ctx := context.Background()
	accs, err := RunProvisionParallel(ctx, *domain, totalPairs*2, 12)
	if err != nil {
		return err
	}
	res, err := RunMaxThroughput(ctx, accs, steps, *msgsPerSender, *bodyBytes, *srcCIDR)
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

func cliBurst(args []string) error {
	fs := flag.NewFlagSet("burst", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain")
	workers := fs.Int("workers", 4, "Concurrent SMTP connections for single sender")
	durationStr := fs.String("duration", "15s", "Burst duration")
	bodyBytes := fs.Int("body-bytes", 512, "Plaintext payload bytes")
	localIP := fs.String("local-ip", "", "Optional local source IP")
	outPath := fs.String("out", "", "Output JSON path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *domain == "" {
		return fmt.Errorf("-domain is required")
	}
	dur, err := time.ParseDuration(*durationStr)
	if err != nil {
		return err
	}
	ctx := context.Background()
	pool, _, err := RunProvision(ctx, *domain, 2, 0, &http.Client{Timeout: 20 * time.Second})
	if err != nil {
		return err
	}
	res, err := RunSingleSenderBurst(ctx, pool.Accounts[0], pool.Accounts[1], *workers, dur, *bodyBytes, *localIP)
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

func cliFanIn(args []string) error {
	fs := flag.NewFlagSet("fan-in", flag.ContinueOnError)
	domain := fs.String("domain", "", "Relay domain")
	senders := fs.Int("senders", 125, "Number of sender accounts fanning into 1 INBOX")
	messages := fs.Int("messages", 1000, "Total messages to fan into 1 INBOX")
	bodyBytes := fs.Int("body-bytes", 512, "Plaintext payload bytes")
	srcCIDR := fs.String("src-cidr", "", "Optional IPv4 CIDR for multi-IP source binding")
	outPath := fs.String("out", "", "Output JSON path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *domain == "" {
		return fmt.Errorf("-domain is required")
	}
	ctx := context.Background()
	accs, err := RunProvisionParallel(ctx, *domain, *senders+1, 12)
	if err != nil {
		return err
	}
	res, err := RunFanInAndRetrieve(ctx, accs, *messages, *bodyBytes, *srcCIDR)
	if err != nil {
		return err
	}
	return writeJSON(*outPath, res)
}

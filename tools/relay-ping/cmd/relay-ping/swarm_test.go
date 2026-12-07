package main

import (
	"context"
	"testing"
	"time"

	"madbench/tools/relay-ping/internal/chatmail"
	"madbench/tools/relay-ping/internal/mailtransport"
)

func TestCIDRIPPool(t *testing.T) {
	pool, err := newCIDRIPPool("10.100.128.0/17")
	if err != nil {
		t.Fatalf("newCIDRIPPool: %v", err)
	}
	if got := pool.ipFor(0); got != "10.100.128.1" {
		t.Fatalf("ipFor(0) = %q, want 10.100.128.1", got)
	}
	if got := pool.ipFor(1); got != "10.100.128.2" {
		t.Fatalf("ipFor(1) = %q, want 10.100.128.2", got)
	}
}

func TestRunIdleScaleMock(t *testing.T) {
	srv := startMockRelay(t)
	accounts := make([]chatmail.Account, 4)
	for i := range accounts {
		accounts[i] = chatmail.Account{
			Username:     "user" + string(rune('a'+i)) + "@test.local",
			Password:     "pass",
			SMTPAddress:  srv.smtpLn.Addr().String(),
			IMAPAddress:  srv.imapLn.Addr().String(),
			SMTPSecurity: mailtransport.SecurityPlain,
			IMAPSecurity: mailtransport.SecurityPlain,
		}
	}

	res, err := RunIdleScale(context.Background(), accounts, []int{2, 4}, 100*time.Millisecond, 4, "")
	if err != nil {
		t.Fatalf("RunIdleScale: %v", err)
	}
	if res.MaxConnected != 4 {
		t.Fatalf("MaxConnected = %d, want 4", res.MaxConnected)
	}
	if len(res.Steps) != 2 || res.Steps[1].Connected != 4 || res.Steps[1].Failed != 0 {
		t.Fatalf("unexpected steps: %+v", res.Steps)
	}
}

func TestRunChatSwarmRealisticAndCascadeMock(t *testing.T) {
	srv := startMockRelay(t)
	accounts := make([]chatmail.Account, 4)
	for i := range accounts {
		accounts[i] = chatmail.Account{
			Username:     "swarm" + string(rune('a'+i)) + "@test.local",
			Password:     "pass",
			SMTPAddress:  srv.smtpLn.Addr().String(),
			IMAPAddress:  srv.imapLn.Addr().String(),
			SMTPSecurity: mailtransport.SecurityPlain,
			IMAPSecurity: mailtransport.SecurityPlain,
		}
	}

	// 1. Open-loop Poisson realistic mode
	res, err := RunChatSwarm(context.Background(), accounts, SwarmConfig{
		Mode:      "realistic",
		RateRPS:   6.0,
		Duration:  800 * time.Millisecond,
		Drain:     3 * time.Second,
		GroupSize: 3,
		BodyBytes: 256,
		Seed:      42,
	})
	if err != nil {
		t.Fatalf("RunChatSwarm realistic: %v", err)
	}
	if res.SentMessages == 0 || res.SendErrors != 0 {
		t.Fatalf("unexpected realistic send stats: %+v", res)
	}
	if res.DeliveredRecvs == 0 {
		t.Fatalf("expected delivered messages > 0, got %+v", res)
	}

	// 2. Group cascade [G2] mode
	cas, err := RunChatSwarm(context.Background(), accounts, SwarmConfig{
		Mode:      "group-cascade",
		GroupSize: 4,
		Senders:   2,
		Drain:     3 * time.Second,
		BodyBytes: 256,
	})
	if err != nil {
		t.Fatalf("RunChatSwarm group-cascade: %v", err)
	}
	if cas.SentMessages != 2 || cas.ExpectedRecvs != 6 || cas.DeliveredRecvs != 6 {
		t.Fatalf("unexpected cascade stats: sent=%d expected=%d delivered=%d", cas.SentMessages, cas.ExpectedRecvs, cas.DeliveredRecvs)
	}

	// 3. Group media [G1] with concurrent 1:1 background traffic
	g1, err := RunChatSwarm(context.Background(), accounts, SwarmConfig{
		Mode:        "group-media",
		GroupSize:   4,
		MediaBytes:  8192,
		Bg1to1Count: 2,
		Drain:       3 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunChatSwarm group-media: %v", err)
	}
	if g1.ByClass["group_media"].Delivered != 3 || g1.ByClass["bg_1to1_text"].Delivered != 2 {
		t.Fatalf("unexpected G1 stats: %+v", g1.ByClass)
	}

	// 4. Large-group realistic mode (steady text+media + simultaneous burst + per-stage SMTP stats)
	lg, err := RunChatSwarm(context.Background(), accounts, SwarmConfig{
		Mode:         "large-group",
		GroupSize:    4,
		SteadyMsgs:   4,
		BurstSenders: 4,
		RateRPS:      20.0,
		BodyBytes:    256,
		MediaBytes:   4096,
		Drain:        4 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunChatSwarm large-group: %v", err)
	}
	if lg.SentMessages != 8 || lg.ExpectedRecvs != 24 || lg.DeliveredRecvs != 24 || lg.SendErrors != 0 {
		t.Fatalf("unexpected large-group stats: sent=%d exp=%d deliv=%d err=%d", lg.SentMessages, lg.ExpectedRecvs, lg.DeliveredRecvs, lg.SendErrors)
	}
	if lg.SMTPRcptMs.Count != 8 || lg.SMTPDataMs.Count != 8 || lg.GroupSkewMs.Count != 8 {
		t.Fatalf("expected granular SMTP & group stats: rcpt=%d data=%d skew=%d", lg.SMTPRcptMs.Count, lg.SMTPDataMs.Count, lg.GroupSkewMs.Count)
	}
}

func TestMockPeerMX(t *testing.T) {
	mx, err := startMockPeerMX("127.0.0.1:0", 0)
	if err != nil {
		t.Fatalf("startMockPeerMX: %v", err)
	}
	defer mx.Close()
	if mx.Addr() == "" {
		t.Fatal("expected non-empty mock MX address")
	}
}

func TestClassicStressBurstAndFanInMock(t *testing.T) {
	srv := startMockRelay(t)
	accounts := make([]chatmail.Account, 6)
	for i := range accounts {
		accounts[i] = chatmail.Account{
			Username:     "cls" + string(rune('a'+i)) + "@test.local",
			Password:     "pass",
			SMTPAddress:  srv.smtpLn.Addr().String(),
			IMAPAddress:  srv.imapLn.Addr().String(),
			SMTPSecurity: mailtransport.SecurityPlain,
			IMAPSecurity: mailtransport.SecurityPlain,
		}
	}

	st, err := RunStress(context.Background(), accounts, 2, 6, 256, "")
	if err != nil {
		t.Fatalf("RunStress: %v", err)
	}
	if st.Delivered != 6 || st.SendErrors != 0 {
		t.Fatalf("unexpected stress result: %+v", st)
	}

	br, err := RunSingleSenderBurst(context.Background(), accounts[0], accounts[1], 2, 300*time.Millisecond, 256, "")
	if err != nil {
		t.Fatalf("RunSingleSenderBurst: %v", err)
	}
	if br.SentMessages == 0 {
		t.Fatalf("expected sent > 0 in burst, got %+v", br)
	}

	fi, err := RunFanInAndRetrieve(context.Background(), accounts, 10, 256, "")
	if err != nil {
		t.Fatalf("RunFanInAndRetrieve: %v", err)
	}
	if fi.SentMessages != 10 || fi.Fetched < 10 || fi.RemainingLeaked != 0 {
		t.Fatalf("unexpected fan-in result: %+v", fi)
	}

	mt, err := RunMaxThroughput(context.Background(), accounts, []int{1, 2}, 2, 256, "")
	if err != nil {
		t.Fatalf("RunMaxThroughput: %v", err)
	}
	if len(mt.Waves) != 2 || mt.TotalDelivered != 6 || mt.PeakE2EPerS <= 0 {
		t.Fatalf("unexpected max-throughput result: %+v", mt)
	}
}

func TestRunChatSwarmLargeFileMock(t *testing.T) {
	srv := startMockRelay(t)
	accounts := make([]chatmail.Account, 8)
	for i := range accounts {
		accounts[i] = chatmail.Account{
			Username:     "lf" + string(rune('a'+i)) + "@test.local",
			Password:     "pass",
			SMTPAddress:  srv.smtpLn.Addr().String(),
			IMAPAddress:  srv.imapLn.Addr().String(),
			SMTPSecurity: mailtransport.SecurityPlain,
			IMAPSecurity: mailtransport.SecurityPlain,
		}
	}
	res, err := RunChatSwarm(context.Background(), accounts, SwarmConfig{
		Mode:       "large-file",
		GroupSize:  5,
		Senders:    2,
		BodyBytes:  512,
		MediaBytes: 32 * 1024,
		Drain:      6 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunChatSwarm large-file: %v", err)
	}
	// 2x 1:1 files (2 deliv) + 1x 5-member group file (4 deliv) + 12 bg_text (12 deliv) = 18 deliveries
	if res.SendErrors != 0 || res.DeliveredRecvs != 18 || res.ExpectedRecvs != 18 {
		t.Fatalf("unexpected large-file result: %+v", res)
	}
	if res.ByClass["file_1to1"].Delivered != 2 || res.ByClass["file_group"].Delivered != 4 {
		t.Fatalf("unexpected class breakdown: %+v", res.ByClass)
	}
	if res.TotalUploadMB <= 0 || res.TotalDownloadMB <= 0 {
		t.Fatalf("expected upload/download MB > 0: up=%.2f down=%.2f", res.TotalUploadMB, res.TotalDownloadMB)
	}
}

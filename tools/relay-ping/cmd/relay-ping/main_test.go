package main

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"madbench/tools/relay-ping/internal/chatmail"
	"madbench/tools/relay-ping/internal/mailtransport"
)

// mockRelay runs an in-process plain SMTP + IMAP (with IDLE, FETCH, STORE, CLOSE) server
// so all relay-ping commands can be end-to-end tested without any external network.
type mockRelay struct {
	mu          sync.Mutex
	mailboxes   map[string][]mockMsg
	nextUID     map[string]uint32
	idleWaiters map[string][]chan uint32

	smtpLn net.Listener
	imapLn net.Listener
}

type mockMsg struct {
	uid     uint32
	raw     []byte
	deleted bool
}

func startMockRelay(t *testing.T) *mockRelay {
	t.Helper()
	smtpLn, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	imapLn, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		smtpLn.Close()
		t.Fatal(err)
	}
	m := &mockRelay{
		mailboxes:   make(map[string][]mockMsg),
		nextUID:     make(map[string]uint32),
		idleWaiters: make(map[string][]chan uint32),
		smtpLn:      smtpLn,
		imapLn:      imapLn,
	}
	go m.serveSMTP()
	go m.serveIMAP()
	t.Cleanup(func() {
		m.smtpLn.Close()
		m.imapLn.Close()
	})
	return m
}

func (m *mockRelay) deliver(rcpt string, raw []byte) {
	m.mu.Lock()
	uid := m.nextUID[rcpt] + 1
	m.nextUID[rcpt] = uid
	cp := append([]byte(nil), raw...)
	m.mailboxes[rcpt] = append(m.mailboxes[rcpt], mockMsg{uid: uid, raw: cp})
	exists := uint32(len(m.mailboxes[rcpt]))
	waiters := append([]chan uint32(nil), m.idleWaiters[rcpt]...)
	m.mu.Unlock()

	for _, ch := range waiters {
		select {
		case ch <- exists:
		default:
		}
	}
}

func (m *mockRelay) serveSMTP() {
	for {
		conn, err := m.smtpLn.Accept()
		if err != nil {
			return
		}
		go m.handleSMTPConn(conn)
	}
}

func (m *mockRelay) handleSMTPConn(conn net.Conn) {
	defer conn.Close()
	w := bufio.NewWriter(conn)
	r := bufio.NewReader(conn)
	write := func(s string) {
		_, _ = w.WriteString(s)
		_ = w.Flush()
	}
	write("220 mock.relay ESMTP\r\n")
	var rcpts []string
	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return
		}
		line = strings.TrimRight(line, "\r\n")
		upper := strings.ToUpper(line)
		switch {
		case strings.HasPrefix(upper, "EHLO"), strings.HasPrefix(upper, "HELO"):
			write("250-mock.relay\r\n250-AUTH PLAIN\r\n250 OK\r\n")
		case strings.HasPrefix(upper, "AUTH PLAIN"):
			write("235 2.7.0 Authentication successful\r\n")
		case strings.HasPrefix(upper, "MAIL FROM:"):
			rcpts = nil
			write("250 2.1.0 OK\r\n")
		case strings.HasPrefix(upper, "RCPT TO:"):
			addr := strings.TrimSpace(line[len("RCPT TO:"):])
			addr = strings.Trim(addr, "<>")
			rcpts = append(rcpts, addr)
			write("250 2.1.5 OK\r\n")
		case upper == "DATA":
			write("354 Start mail input\r\n")
			var data []byte
			for {
				dl, err := r.ReadString('\n')
				if err != nil {
					return
				}
				trimmed := strings.TrimRight(dl, "\r\n")
				if trimmed == "." {
					break
				}
				trimmed = strings.TrimPrefix(trimmed, ".")
				data = append(data, trimmed...)
				data = append(data, '\r', '\n')
			}
			for _, rcpt := range rcpts {
				m.deliver(rcpt, data)
			}
			rcpts = nil
			write("250 2.0.0 OK\r\n")
		case upper == "RSET":
			rcpts = nil
			write("250 2.0.0 OK\r\n")
		case upper == "QUIT":
			write("221 2.0.0 Bye\r\n")
			return
		default:
			write("250 OK\r\n")
		}
	}
}

func (m *mockRelay) serveIMAP() {
	for {
		conn, err := m.imapLn.Accept()
		if err != nil {
			return
		}
		go m.handleIMAPConn(conn)
	}
}

func (m *mockRelay) handleIMAPConn(conn net.Conn) {
	defer conn.Close()
	w := bufio.NewWriter(conn)
	r := bufio.NewReader(conn)
	write := func(s string) {
		_, _ = w.WriteString(s)
		_ = w.Flush()
	}
	write("* OK [CAPABILITY IMAP4rev1 IDLE AUTH=PLAIN] mock IMAP ready\r\n")

	var user string
	var idleCh chan uint32
	defer func() {
		if user != "" && idleCh != nil {
			m.mu.Lock()
			list := m.idleWaiters[user]
			for i, ch := range list {
				if ch == idleCh {
					m.idleWaiters[user] = append(list[:i], list[i+1:]...)
					break
				}
			}
			m.mu.Unlock()
		}
	}()

	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return
		}
		line = strings.TrimRight(line, "\r\n")
		parts := strings.SplitN(line, " ", 3)
		if len(parts) < 2 {
			continue
		}
		tag := parts[0]
		cmd := strings.ToUpper(parts[1])
		rest := ""
		if len(parts) == 3 {
			rest = parts[2]
		}

		switch cmd {
		case "CAPABILITY":
			write("* CAPABILITY IMAP4rev1 IDLE AUTH=PLAIN\r\n" + tag + " OK CAPABILITY completed\r\n")
		case "LOGIN":
			fields := strings.Fields(rest)
			if len(fields) >= 1 {
				user = strings.Trim(fields[0], "\"")
			}
			write(tag + " OK LOGIN completed\r\n")
		case "SELECT":
			m.mu.Lock()
			exists := len(m.mailboxes[user])
			uidNext := m.nextUID[user] + 1
			m.mu.Unlock()
			write(fmt.Sprintf("* %d EXISTS\r\n* 0 RECENT\r\n* OK [UIDVALIDITY 1] ok\r\n* OK [UIDNEXT %d] ok\r\n%s OK [READ-WRITE] SELECT completed\r\n", exists, uidNext, tag))
		case "IDLE":
			if idleCh == nil {
				idleCh = make(chan uint32, 32)
				m.mu.Lock()
				m.idleWaiters[user] = append(m.idleWaiters[user], idleCh)
				m.mu.Unlock()
			}
			write("+ idling\r\n")
			doneCh := make(chan struct{})
			go func() {
				for {
					dl, err := r.ReadString('\n')
					if err != nil || strings.EqualFold(strings.TrimSpace(dl), "DONE") {
						close(doneCh)
						return
					}
				}
			}()
		idleLoop:
			for {
				select {
				case n := <-idleCh:
					write(fmt.Sprintf("* %d EXISTS\r\n", n))
				case <-doneCh:
					break idleLoop
				}
			}
			write(tag + " OK IDLE terminated\r\n")
		case "FETCH":
			m.handleMockFetch(write, user, tag, rest, false)
		case "UID":
			sub := strings.SplitN(rest, " ", 2)
			if len(sub) < 2 {
				write(tag + " BAD invalid UID command\r\n")
				continue
			}
			switch strings.ToUpper(sub[0]) {
			case "FETCH":
				m.handleMockFetch(write, user, tag, sub[1], true)
			case "STORE":
				m.handleMockStoreDeleted(write, user, tag, sub[1])
			default:
				write(tag + " OK completed\r\n")
			}
		case "CLOSE":
			m.mu.Lock()
			kept := m.mailboxes[user][:0]
			for _, msg := range m.mailboxes[user] {
				if !msg.deleted {
					kept = append(kept, msg)
				}
			}
			m.mailboxes[user] = kept
			m.mu.Unlock()
			write(tag + " OK CLOSE completed\r\n")
		case "LOGOUT":
			write("* BYE logging out\r\n" + tag + " OK LOGOUT completed\r\n")
			return
		default:
			write(tag + " OK completed\r\n")
		}
	}
}

func (m *mockRelay) handleMockFetch(write func(string), user, tag, args string, byUID bool) {
	seqPart := strings.Fields(args)[0]
	isHeaders := strings.Contains(strings.ToUpper(args), "HEADER.FIELDS")

	m.mu.Lock()
	msgs := append([]mockMsg(nil), m.mailboxes[user]...)
	m.mu.Unlock()

	for idx, msg := range msgs {
		seq := uint32(idx + 1)
		num := seq
		if byUID {
			num = msg.uid
		}
		if !matchNumSet(seqPart, num) {
			continue
		}
		if isHeaders {
			hdr := extractMockHeader(msg.raw)
			write(fmt.Sprintf("* %d FETCH (UID %d RFC822.SIZE %d BODY[HEADER.FIELDS (MESSAGE-ID X-MICROSOFT-ORIGINAL-MESSAGE-ID CHAT-IS-POST-MESSAGE)] {%d}\r\n%s)\r\n",
				seq, msg.uid, len(msg.raw), len(hdr), hdr))
		} else {
			write(fmt.Sprintf("* %d FETCH (UID %d RFC822.SIZE %d BODY[] {%d}\r\n%s)\r\n",
				seq, msg.uid, len(msg.raw), len(msg.raw), string(msg.raw)))
		}
	}
	write(tag + " OK FETCH completed\r\n")
}

func (m *mockRelay) handleMockStoreDeleted(write func(string), user, tag, args string) {
	uidPart := strings.Fields(args)[0]
	m.mu.Lock()
	for i := range m.mailboxes[user] {
		if matchNumSet(uidPart, m.mailboxes[user][i].uid) {
			m.mailboxes[user][i].deleted = true
		}
	}
	m.mu.Unlock()
	write(tag + " OK UID STORE completed\r\n")
}

func matchNumSet(spec string, num uint32) bool {
	for _, part := range strings.Split(spec, ",") {
		if a, b, ok := strings.Cut(part, ":"); ok {
			lo, _ := strconv.Atoi(a)
			hi := int(num)
			if b != "*" {
				hi, _ = strconv.Atoi(b)
			}
			if int(num) >= lo && int(num) <= hi {
				return true
			}
		} else {
			v, _ := strconv.Atoi(part)
			if uint32(v) == num {
				return true
			}
		}
	}
	return false
}

func extractMockHeader(raw []byte) string {
	for _, line := range strings.Split(string(raw), "\r\n") {
		if strings.HasPrefix(strings.ToLower(line), "message-id:") {
			return line + "\r\n\r\n"
		}
	}
	return "\r\n"
}

func TestEndToEndProvisionPingSendAndRetrieve(t *testing.T) {
	relay := startMockRelay(t)
	smtpHost, smtpPort, _ := net.SplitHostPort(relay.smtpLn.Addr().String())
	imapHost, imapPort, _ := net.SplitHostPort(relay.imapLn.Addr().String())

	counter := 0
	var mu sync.Mutex
	httpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		counter++
		id := counter
		mu.Unlock()
		email := fmt.Sprintf("u%d@mock.relay", id)
		dclogin := fmt.Sprintf("dclogin:%s/?p=pw%d&v=1&ih=%s&ip=%s&is=plain&sh=%s&sp=%s&ss=plain",
			email, id, imapHost, imapPort, smtpHost, smtpPort)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"email":%q,"password":"pw%d","dclogin_url":%q}`, email, id, dclogin)
	}))
	defer httpSrv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	// 1. Provision 3 accounts
	pool, provRes, err := RunProvision(ctx, httpSrv.URL, 3, 0, httpSrv.Client())
	if err != nil {
		t.Fatalf("RunProvision failed: %v", err)
	}
	if provRes.Created != 3 || provRes.Errors != 0 {
		t.Fatalf("unexpected provision result: %+v", provRes)
	}

	// 2. Run 1:1 Ping (SMTP -> IMAP IDLE -> BODY.PEEK[])
	pingRes, err := RunPing(ctx, "mock.relay", pool.Accounts[0], pool.Accounts[1], 3, 10, 128, &mailtransport.DialOptions{LocalIP: "127.0.0.1"})
	if err != nil {
		t.Fatalf("RunPing failed: %v", err)
	}
	if pingRes.Count != 3 || pingRes.TotalE2EMs.Count != 3 || pingRes.WireSizeBytes < 200 {
		t.Fatalf("unexpected ping result: %+v", pingRes)
	}

	// 3. Send a 2-recipient group message (u1 -> u2 & u3)
	sendRes, err := RunSend(ctx, "mock.relay", pool.Accounts[0], []chatmail.Account{pool.Accounts[1], pool.Accounts[2]}, 2, 128, nil)
	if err != nil {
		t.Fatalf("RunSend failed: %v", err)
	}
	if sendRes.Sent != 2 || len(sendRes.Recipients) != 2 {
		t.Fatalf("unexpected send result: %+v", sendRes)
	}

	// 4. Verify inbox-count on u2 (3 ping + 2 group = 5) and u3 (2 group)
	cnt2, err := RunInboxCount(ctx, pool.Accounts[1], nil)
	if err != nil || cnt2.Exists != 5 {
		t.Fatalf("u2 inbox-count: exists=%d err=%v", cnt2.Exists, err)
	}
	cnt3, err := RunInboxCount(ctx, pool.Accounts[2], nil)
	if err != nil || cnt3.Exists != 2 {
		t.Fatalf("u3 inbox-count: exists=%d err=%v", cnt3.Exists, err)
	}

	// 5. Full IMAP retrieve + delete + CLOSE verification on u2 (all 5 fetched & deleted -> 0 remaining)
	retRes, err := RunIMAPRetrieve(ctx, pool.Accounts[1], 2, 2, true, nil)
	if err != nil {
		t.Fatalf("RunIMAPRetrieve failed: %v", err)
	}
	if retRes.ExistsInitial != 5 || retRes.PrefetchedUIDs != 5 || retRes.BodiesFetched != 5 || retRes.RemainingAfterDelete != 0 {
		t.Fatalf("unexpected retrieve result: %+v", retRes)
	}
}

func TestCalcStatsPercentiles(t *testing.T) {
	st := CalcStats([]float64{10, 20, 30, 40, 50})
	if st.Count != 5 || st.MinMs != 10 || st.AvgMs != 30 || st.P50Ms != 30 || st.MaxMs != 50 {
		t.Fatalf("unexpected stats: %+v", st)
	}
}

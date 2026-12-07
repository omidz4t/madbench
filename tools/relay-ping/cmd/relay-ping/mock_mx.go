package main

import (
	"bufio"
	"fmt"
	"math/rand"
	"net"
	"strings"
	"sync"
	"sync/atomic"
)

// mockPeerMX is an in-process SMTP listener for [G3] mixed local + federated group tests.
// It accepts MAIL FROM / RCPT TO / DATA and optionally returns 451 temporary failures
// on a configurable percentage of recipients to test local-delivery isolation.
type mockPeerMX struct {
	ln       net.Listener
	failPct  float64
	accepted int64
	tempfail int64
	stopOnce sync.Once
	wg       sync.WaitGroup
}

func startMockPeerMX(listenAddr string, failPct float64) (*mockPeerMX, error) {
	if listenAddr == "" {
		listenAddr = "127.0.0.1:0"
	}
	ln, err := net.Listen("tcp", listenAddr)
	if err != nil {
		return nil, fmt.Errorf("mock-mx listen %s: %w", listenAddr, err)
	}
	m := &mockPeerMX{ln: ln, failPct: failPct}
	m.wg.Add(1)
	go m.serve()
	return m, nil
}

func (m *mockPeerMX) Addr() string {
	return m.ln.Addr().String()
}

func (m *mockPeerMX) Stats() (accepted int64, tempfail int64) {
	return atomic.LoadInt64(&m.accepted), atomic.LoadInt64(&m.tempfail)
}

func (m *mockPeerMX) Close() {
	m.stopOnce.Do(func() {
		_ = m.ln.Close()
	})
	m.wg.Wait()
}

func (m *mockPeerMX) serve() {
	defer m.wg.Done()
	for {
		conn, err := m.ln.Accept()
		if err != nil {
			return
		}
		m.wg.Add(1)
		go func(c net.Conn) {
			defer m.wg.Done()
			defer c.Close()
			m.handleConn(c)
		}(conn)
	}
}

func (m *mockPeerMX) handleConn(conn net.Conn) {
	r := bufio.NewReader(conn)
	w := func(line string) { _, _ = conn.Write([]byte(line + "\r\n")) }
	rng := rand.New(rand.NewSource(42))
	w("220 mock-peer-mx.local ESMTP Ready")
	inData := false
	rcpts := 0
	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return
		}
		line = strings.TrimRight(line, "\r\n")
		if inData {
			if line == "." {
				inData = false
				atomic.AddInt64(&m.accepted, int64(rcpts))
				rcpts = 0
				w("250 2.0.0 OK queued")
			}
			continue
		}
		upper := strings.ToUpper(line)
		switch {
		case strings.HasPrefix(upper, "EHLO"), strings.HasPrefix(upper, "HELO"):
			w("250-mock-peer-mx.local")
			w("250 SIZE 52428800")
		case strings.HasPrefix(upper, "MAIL FROM:"):
			rcpts = 0
			w("250 2.1.0 OK")
		case strings.HasPrefix(upper, "RCPT TO:"):
			if m.failPct > 0 && rng.Float64()*100.0 < m.failPct {
				atomic.AddInt64(&m.tempfail, 1)
				w("451 4.3.0 Temporary simulated remote MX failure")
			} else {
				rcpts++
				w("250 2.1.5 OK")
			}
		case upper == "DATA":
			inData = true
			w("354 End data with <CR><LF>.<CR><LF>")
		case upper == "RSET":
			rcpts = 0
			w("250 OK")
		case upper == "QUIT":
			w("221 Bye")
			return
		default:
			w("250 OK")
		}
	}
}

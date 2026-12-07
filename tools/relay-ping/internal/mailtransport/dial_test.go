package mailtransport

import (
	"context"
	"net"
	"testing"
	"time"
)

func TestHostFromAddrAndTLSConfig(t *testing.T) {
	if got := HostFromAddr("mail.example.org:993"); got != "mail.example.org" {
		t.Fatalf("got %q", got)
	}
	if got := HostFromAddr("[2001:db8::1]:465"); got != "2001:db8::1" {
		t.Fatalf("ipv6 got %q", got)
	}
	cfg := TLSConfig("[2001:db8::1]", true)
	if cfg.ServerName != "2001:db8::1" || !cfg.InsecureSkipVerify {
		t.Fatalf("unexpected tls config: %+v", cfg)
	}
}

func TestDialTCPWithLocalIPBinding(t *testing.T) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	accepted := make(chan string, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		host, _, _ := net.SplitHostPort(conn.RemoteAddr().String())
		accepted <- host
	}()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	conn, err := DialTCP(ctx, ln.Addr().String(), &DialOptions{LocalIP: "127.0.0.1"})
	if err != nil {
		t.Fatalf("DialTCP failed: %v", err)
	}
	defer conn.Close()

	select {
	case got := <-accepted:
		if got != "127.0.0.1" {
			t.Fatalf("expected peer IP 127.0.0.1, got %q", got)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for accept")
	}
}

func TestDialTCPInvalidLocalIP(t *testing.T) {
	_, err := DialTCP(context.Background(), "127.0.0.1:1", &DialOptions{LocalIP: "not-an-ip"})
	if err == nil {
		t.Fatal("expected error for invalid local IP")
	}
}

// Package mailtransport provides bare-bone SMTP and IMAP dialers supporting
// SSL, STARTTLS, plain TCP, and optional local source-IP binding (for Cloud VLAN / IPv6 /64).
package mailtransport

import (
	"context"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"strings"
	"time"

	"github.com/emersion/go-imap/v2/imapclient"
	"github.com/emersion/go-smtp"
)

// Security is a dclogin socket security mode (`is` / `ss`).
type Security string

const (
	SecuritySSL      Security = "ssl"
	SecurityStartTLS Security = "starttls"
	SecurityPlain    Security = "plain"
	SecurityDefault  Security = "default"
)

const defaultDialTimeout = 15 * time.Second

// SMTPClientWrapper wraps *smtp.Client for reuse across callers.
type SMTPClientWrapper struct {
	Client *smtp.Client
}

// DialOptions controls optional TCP dialing behavior such as local source-IP binding.
type DialOptions struct {
	LocalIP string
	Timeout time.Duration
}

// TLSConfig builds TLS settings for a mail host.
func TLSConfig(host string, insecure bool) *tls.Config {
	return &tls.Config{
		ServerName:         stripBrackets(host),
		InsecureSkipVerify: insecure,
		MinVersion:         tls.VersionTLS12,
	}
}

// DialTCP opens a raw TCP connection with optional local source IP binding.
func DialTCP(ctx context.Context, addr string, opts *DialOptions) (net.Conn, error) {
	timeout := defaultDialTimeout
	var localAddr net.Addr
	if opts != nil {
		if opts.Timeout > 0 {
			timeout = opts.Timeout
		}
		if ipStr := strings.TrimSpace(opts.LocalIP); ipStr != "" {
			ip := net.ParseIP(ipStr)
			if ip == nil {
				return nil, fmt.Errorf("invalid local IP %q", ipStr)
			}
			localAddr = &net.TCPAddr{IP: ip}
		}
	}
	d := &net.Dialer{
		Timeout:   timeout,
		LocalAddr: localAddr,
	}
	if deadline, ok := ctx.Deadline(); ok {
		if rem := time.Until(deadline); rem < d.Timeout {
			if rem <= 0 {
				rem = time.Millisecond
			}
			d.Timeout = rem
		}
	}
	return d.DialContext(ctx, "tcp", addr)
}

// DialSMTP opens an SMTP client using the given security mode and optional dial options.
func DialSMTP(ctx context.Context, addr string, sec Security, tlsCfg *tls.Config, opts *DialOptions) (*smtp.Client, error) {
	conn, err := DialTCP(ctx, addr, opts)
	if err != nil {
		return nil, err
	}
	var c *smtp.Client
	switch NormalizeSecurity(sec) {
	case SecurityPlain:
		c = smtp.NewClient(conn)
	case SecuritySSL, SecurityDefault:
		tlsConn := tls.Client(conn, tlsCfg)
		if err := tlsConn.HandshakeContext(ctx); err != nil {
			conn.Close()
			return nil, err
		}
		c = smtp.NewClient(tlsConn)
	case SecurityStartTLS:
		var err error
		c, err = smtp.NewClientStartTLS(conn, tlsCfg)
		if err != nil {
			conn.Close()
			return nil, err
		}
	default:
		conn.Close()
		return nil, fmt.Errorf("unsupported smtp security %q", sec)
	}
	// Postfix (Chatmail Relay) rejects default "EHLO localhost" with 504; always use a valid FQDN.
	helo := "madbench.local"
	if tlsCfg != nil && strings.Contains(tlsCfg.ServerName, ".") {
		helo = tlsCfg.ServerName
	}
	if err := c.Hello(helo); err != nil {
		_ = c.Close()
		return nil, fmt.Errorf("smtp EHLO %s: %w", helo, err)
	}
	return c, nil
}

// DialIMAP opens an IMAP client using the given security mode and optional dial options.
func DialIMAP(ctx context.Context, addr string, sec Security, debugLog io.Writer, tlsCfg *tls.Config, opts *DialOptions, customize func(*imapclient.Options)) (*imapclient.Client, error) {
	imapOpts := &imapclient.Options{
		TLSConfig:   tlsCfg,
		DebugWriter: debugLog,
	}
	if customize != nil {
		customize(imapOpts)
	}
	conn, err := DialTCP(ctx, addr, opts)
	if err != nil {
		return nil, err
	}
	switch NormalizeSecurity(sec) {
	case SecurityPlain:
		return imapclient.New(conn, imapOpts), nil
	case SecuritySSL, SecurityDefault:
		tlsConn := tls.Client(conn, tlsCfg)
		if err := tlsConn.HandshakeContext(ctx); err != nil {
			conn.Close()
			return nil, err
		}
		return imapclient.New(tlsConn, imapOpts), nil
	case SecurityStartTLS:
		c, err := imapclient.NewStartTLS(conn, imapOpts)
		if err != nil {
			conn.Close()
			return nil, err
		}
		return c, nil
	default:
		conn.Close()
		return nil, fmt.Errorf("unsupported imap security %q", sec)
	}
}

// NormalizeSecurity canonicalizes a dclogin security string.
func NormalizeSecurity(sec Security) Security {
	switch strings.ToLower(strings.TrimSpace(string(sec))) {
	case "ssl":
		return SecuritySSL
	case "starttls":
		return SecurityStartTLS
	case "plain":
		return SecurityPlain
	case "default", "":
		return SecurityDefault
	default:
		return sec
	}
}

// HostFromAddr extracts the hostname from host:port (for TLS ServerName).
func HostFromAddr(addr string) string {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return stripBrackets(addr)
	}
	return stripBrackets(host)
}

func stripBrackets(host string) string {
	return strings.Trim(host, "[]")
}

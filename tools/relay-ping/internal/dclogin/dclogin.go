// Package dclogin parses Delta Chat dclogin URIs for relay interoperability and benchmarking.
//
// Spec: https://github.com/deltachat/interface/blob/master/uri-schemes.md#DCLOGIN
package dclogin

import (
	"fmt"
	"net/url"
	"strconv"
	"strings"
)

// Account holds credentials and mail endpoints parsed from a dclogin URI.
type Account struct {
	Email    string
	Password string
	Version  int

	IMAPHost     string
	IMAPPort     string
	IMAPSecurity string // ssl | starttls | default | plain

	SMTPHost     string
	SMTPPort     string
	SMTPSecurity string

	// ImapCertCheck is the `ic` query param (3 = accept invalid/self-signed certs).
	ImapCertCheck int
}

// IMAPAddr returns host:port for IMAP.
func (a Account) IMAPAddr() string {
	return joinHostPort(a.IMAPHost, a.IMAPPort)
}

// SMTPAddr returns host:port for SMTP submission.
func (a Account) SMTPAddr() string {
	return joinHostPort(a.SMTPHost, a.SMTPPort)
}

// Parse decodes a dclogin:... URI (with or without // after the scheme).
func Parse(raw string) (Account, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return Account{}, fmt.Errorf("empty dclogin URI")
	}
	if !strings.HasPrefix(strings.ToLower(raw), "dclogin:") {
		return Account{}, fmt.Errorf("expected dclogin: scheme, got %q", truncate(raw, 40))
	}
	payload := strings.TrimPrefix(raw[len("dclogin:"):], "//")

	var query string
	if i := strings.Index(payload, "?"); i >= 0 {
		query = payload[i+1:]
		payload = payload[:i]
	}
	payload = strings.TrimSuffix(payload, "/")
	if slash := strings.Index(payload, "/"); slash >= 0 {
		payload = payload[:slash]
	}
	email := strings.TrimSpace(payload)
	if email == "" {
		return Account{}, fmt.Errorf("dclogin missing email address")
	}

	q, err := url.ParseQuery(query)
	if err != nil {
		return Account{}, fmt.Errorf("parse dclogin query: %w", err)
	}
	pass := q.Get("p")
	if pass == "" {
		return Account{}, fmt.Errorf("dclogin missing password query param p")
	}
	ver := 1
	if vs := strings.TrimSpace(q.Get("v")); vs != "" {
		ver, err = strconv.Atoi(vs)
		if err != nil || ver < 1 {
			return Account{}, fmt.Errorf("invalid dclogin version v=%q", vs)
		}
	}
	ic := 0
	if ics := strings.TrimSpace(q.Get("ic")); ics != "" {
		ic, err = strconv.Atoi(ics)
		if err != nil {
			return Account{}, fmt.Errorf("invalid dclogin ic=%q", ics)
		}
	}
	acc := Account{
		Email:         email,
		Password:      pass,
		Version:       ver,
		IMAPHost:      strings.TrimSpace(q.Get("ih")),
		IMAPPort:      strings.TrimSpace(q.Get("ip")),
		IMAPSecurity:  strings.TrimSpace(q.Get("is")),
		SMTPHost:      strings.TrimSpace(q.Get("sh")),
		SMTPPort:      strings.TrimSpace(q.Get("sp")),
		SMTPSecurity:  strings.TrimSpace(q.Get("ss")),
		ImapCertCheck: ic,
	}
	if acc.IMAPHost == "" || acc.IMAPPort == "" {
		return Account{}, fmt.Errorf("dclogin missing ih/ip (imap host/port)")
	}
	if acc.SMTPHost == "" || acc.SMTPPort == "" {
		return Account{}, fmt.Errorf("dclogin missing sh/sp (smtp host/port)")
	}
	if acc.IMAPSecurity == "" {
		acc.IMAPSecurity = "default"
	}
	if acc.SMTPSecurity == "" {
		acc.SMTPSecurity = "default"
	}
	return acc, nil
}

func joinHostPort(host, port string) string {
	host = strings.TrimSpace(host)
	port = strings.TrimSpace(port)
	if strings.Contains(host, ":") && !strings.HasPrefix(host, "[") {
		host = "[" + host + "]"
	}
	return host + ":" + port
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "..."
}

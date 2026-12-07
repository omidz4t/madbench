// Package chatmail provisions temporary relay accounts via POST /new
// and resolves their SMTP/IMAP connection settings.
package chatmail

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"madbench/tools/relay-ping/internal/dclogin"
	"madbench/tools/relay-ping/internal/mailtransport"
)

// Account represents a provisioned chatmail/madmail relay account.
type Account struct {
	Username     string                 `json:"username"`
	Password     string                 `json:"password"`
	SMTPAddress  string                 `json:"smtp_address"`
	IMAPAddress  string                 `json:"imap_address"`
	SMTPSecurity mailtransport.Security `json:"smtp_security"`
	IMAPSecurity mailtransport.Security `json:"imap_security"`
	InsecureTLS  bool                   `json:"insecure_tls,omitempty"`
	DcloginURL   string                 `json:"dclogin_url,omitempty"`
}

// MailSettings holds resolved SMTP/IMAP endpoints for client login.
type MailSettings struct {
	SMTPAddr     string
	IMAPAddr     string
	SMTPSecurity mailtransport.Security
	IMAPSecurity mailtransport.Security
	InsecureTLS  bool
}

type rawAccount struct {
	Username string `json:"username"`
	User     string `json:"user"`
	Email    string `json:"email"`

	Password string `json:"password"`
	Pass     string `json:"pass"`

	DcloginURL string `json:"dclogin_url"`

	SMTPAddress string `json:"smtp"`
	SMTPServer  string `json:"smtp_server"`
	SMTPHost    string `json:"smtp_host"`
	SMTPPort    string `json:"smtp_port"`

	IMAPAddress string `json:"imap"`
	IMAPServer  string `json:"imap_server"`
	IMAPHost    string `json:"imap_host"`
	IMAPPort    string `json:"imap_port"`
}

// EndpointFromDomain converts a domain or base URL into its POST /new URL.
func EndpointFromDomain(domain string) (string, error) {
	domain = strings.TrimSpace(domain)
	if domain == "" {
		return "", fmt.Errorf("domain is empty")
	}
	u, err := url.Parse(domain)
	if err != nil {
		return "", fmt.Errorf("invalid domain: %w", err)
	}
	if u.Scheme == "" {
		u, err = url.Parse("https://" + domain)
		if err != nil {
			return "", fmt.Errorf("invalid domain: %w", err)
		}
	}
	if u.Host == "" {
		return "", fmt.Errorf("invalid domain host")
	}
	u.Path = "/new"
	u.RawQuery = ""
	u.Fragment = ""
	return u.String(), nil
}

// DefaultMailAddrsFromDomain returns the default SMTP (:587) and IMAP (:993) endpoints for a domain.
func DefaultMailAddrsFromDomain(domain string) (smtpAddr, imapAddr string, err error) {
	domain = strings.TrimSpace(domain)
	u, parseErr := url.Parse(domain)
	if parseErr != nil {
		return "", "", fmt.Errorf("invalid domain: %w", parseErr)
	}
	if u.Scheme == "" {
		u, parseErr = url.Parse("https://" + domain)
		if parseErr != nil {
			return "", "", fmt.Errorf("invalid domain: %w", parseErr)
		}
	}
	if u.Hostname() == "" {
		return "", "", fmt.Errorf("invalid domain host")
	}
	host := u.Hostname()
	return host + ":587", host + ":993", nil
}

// FetchAccountForDomain provisions via POST /new, falling back to plain HTTP on IP relays
// when HTTPS fails with a certificate error.
func FetchAccountForDomain(ctx context.Context, domain string, client *http.Client) (Account, error) {
	endpoint, err := EndpointFromDomain(domain)
	if err != nil {
		return Account{}, err
	}
	acc, err := FetchAccount(ctx, endpoint, client)
	if err == nil {
		return acc, nil
	}
	if httpEndpoint, ok := httpNewFallbackEndpoint(domain, err); ok {
		return FetchAccount(ctx, httpEndpoint, client)
	}
	return Account{}, err
}

// FetchAccount sends POST to an explicit /new endpoint and parses the returned credentials.
func FetchAccount(ctx context.Context, endpoint string, client *http.Client) (Account, error) {
	if client == nil {
		client = &http.Client{Timeout: 20 * time.Second}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, nil)
	if err != nil {
		return Account{}, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return Account{}, err
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(resp.Body)
	if err != nil {
		return Account{}, fmt.Errorf("read response: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		trimmed := strings.TrimSpace(string(respBody))
		if len(trimmed) > 512 {
			trimmed = trimmed[:512]
		}
		return Account{}, fmt.Errorf("unexpected status %d: %s", resp.StatusCode, trimmed)
	}

	var raw rawAccount
	if err := json.Unmarshal(respBody, &raw); err != nil {
		return Account{}, fmt.Errorf("decode response: %w", err)
	}

	account := Account{
		Username:    firstNonEmpty(raw.Username, raw.User, raw.Email),
		Password:    firstNonEmpty(raw.Password, raw.Pass),
		DcloginURL:  strings.TrimSpace(raw.DcloginURL),
		SMTPAddress: firstNonEmpty(raw.SMTPAddress, raw.SMTPServer, joinHostPort(raw.SMTPHost, raw.SMTPPort)),
		IMAPAddress: firstNonEmpty(raw.IMAPAddress, raw.IMAPServer, joinHostPort(raw.IMAPHost, raw.IMAPPort)),
	}
	applyDcloginURL(&account)
	if account.Username == "" || account.Password == "" {
		return Account{}, fmt.Errorf("provisioning response missing username or password")
	}
	return account, nil
}

// ResolveMailSettings fills SMTP/IMAP addresses and security modes for an account.
func ResolveMailSettings(acc Account, domain string) (MailSettings, error) {
	defaultSMTP, defaultIMAP, err := DefaultMailAddrsFromDomain(domain)
	if err != nil {
		return MailSettings{}, err
	}
	ms := MailSettings{
		SMTPAddr:     firstNonEmpty(acc.SMTPAddress, defaultSMTP),
		IMAPAddr:     firstNonEmpty(acc.IMAPAddress, defaultIMAP),
		SMTPSecurity: acc.SMTPSecurity,
		IMAPSecurity: acc.IMAPSecurity,
		InsecureTLS:  acc.InsecureTLS,
	}
	if ms.SMTPSecurity == "" {
		ms.SMTPSecurity = mailtransport.SecurityStartTLS
	}
	if ms.IMAPSecurity == "" {
		ms.IMAPSecurity = mailtransport.SecuritySSL
	}
	return ms, nil
}

func applyDcloginURL(acc *Account) {
	if acc == nil || acc.DcloginURL == "" {
		return
	}
	dc, err := dclogin.Parse(acc.DcloginURL)
	if err != nil {
		return
	}
	if dc.Email != "" {
		acc.Username = dc.Email
	}
	if dc.Password != "" {
		acc.Password = dc.Password
	}
	acc.IMAPAddress = dc.IMAPAddr()
	acc.SMTPAddress = dc.SMTPAddr()
	acc.IMAPSecurity = mailtransport.Security(dc.IMAPSecurity)
	acc.SMTPSecurity = mailtransport.Security(dc.SMTPSecurity)
	acc.InsecureTLS = dc.ImapCertCheck == 3
}

func firstNonEmpty(values ...string) string {
	for _, v := range values {
		if strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func joinHostPort(host, port string) string {
	host = strings.TrimSpace(host)
	port = strings.TrimSpace(port)
	if host == "" || port == "" {
		return ""
	}
	return host + ":" + port
}

func httpNewFallbackEndpoint(domain string, err error) (string, bool) {
	if !tlsCertProblem(err) {
		return "", false
	}
	host := domainHost(domain)
	if host == "" || net.ParseIP(host) == nil {
		return "", false
	}
	if strings.HasPrefix(strings.ToLower(strings.TrimSpace(domain)), "http://") {
		return "", false
	}
	return "http://" + host + "/new", true
}

func domainHost(domain string) string {
	domain = strings.TrimSpace(domain)
	u, err := url.Parse(domain)
	if err != nil {
		return ""
	}
	if u.Scheme == "" {
		u, err = url.Parse("https://" + domain)
		if err != nil {
			return ""
		}
	}
	return u.Hostname()
}

func tlsCertProblem(err error) bool {
	var certErr *tls.CertificateVerificationError
	if errors.As(err, &certErr) {
		return true
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "certificate") ||
		strings.Contains(msg, "x509") ||
		strings.Contains(msg, "tls: failed to verify")
}

package chatmail

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"madbench/tools/relay-ping/internal/mailtransport"
)

func TestApplyDcloginURL(t *testing.T) {
	acc := Account{
		Username: "old@example.com",
		Password: "old",
		DcloginURL: "dclogin:user@[198.51.100.10]/?p=secret&v=1" +
			"&ih=198.51.100.10&ip=993&is=ssl&sh=198.51.100.10&sp=465&ss=ssl&ic=3",
	}
	applyDcloginURL(&acc)
	if acc.Username != "user@[198.51.100.10]" {
		t.Fatalf("username: got %q", acc.Username)
	}
	if acc.Password != "secret" {
		t.Fatalf("password: got %q", acc.Password)
	}
	if acc.IMAPAddress != "198.51.100.10:993" || acc.SMTPAddress != "198.51.100.10:465" {
		t.Fatalf("addrs: imap=%q smtp=%q", acc.IMAPAddress, acc.SMTPAddress)
	}
	if acc.IMAPSecurity != mailtransport.SecuritySSL || acc.SMTPSecurity != mailtransport.SecuritySSL {
		t.Fatalf("security: imap=%q smtp=%q", acc.IMAPSecurity, acc.SMTPSecurity)
	}
	if !acc.InsecureTLS {
		t.Fatal("expected insecure TLS from ic=3")
	}
}

func TestResolveMailSettingsDefaults(t *testing.T) {
	ms, err := ResolveMailSettings(Account{}, "https://198.51.100.10/")
	if err != nil {
		t.Fatal(err)
	}
	if ms.SMTPAddr != "198.51.100.10:587" || ms.IMAPAddr != "198.51.100.10:993" {
		t.Fatalf("defaults: smtp=%q imap=%q", ms.SMTPAddr, ms.IMAPAddr)
	}
	if ms.SMTPSecurity != mailtransport.SecurityStartTLS || ms.IMAPSecurity != mailtransport.SecuritySSL {
		t.Fatalf("security defaults: smtp=%q imap=%q", ms.SMTPSecurity, ms.IMAPSecurity)
	}
}

func TestFetchAccountFromMockServer(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/new" {
			http.Error(w, "bad request", http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"email": "abc123@relay.test",
			"password": "pw-secret",
			"dclogin_url": "dclogin:abc123@relay.test/?p=pw-secret&v=1&ih=relay.test&ip=993&is=ssl&sh=relay.test&sp=465&ss=ssl"
		}`))
	}))
	defer srv.Close()

	acc, err := FetchAccountForDomain(context.Background(), srv.URL, srv.Client())
	if err != nil {
		t.Fatalf("FetchAccountForDomain failed: %v", err)
	}
	if acc.Username != "abc123@relay.test" || acc.Password != "pw-secret" {
		t.Fatalf("unexpected account: %+v", acc)
	}
	if acc.SMTPAddress != "relay.test:465" || acc.IMAPAddress != "relay.test:993" {
		t.Fatalf("unexpected endpoints: %+v", acc)
	}
}

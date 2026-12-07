package dclogin

import "testing"

func TestParseModernQueryForm(t *testing.T) {
	raw := "dclogin:alice@[127.0.0.1]/?p=secret123&v=1&ih=127.0.0.1&ip=1143&is=plain&sh=127.0.0.1&sp=2525&ss=plain&ic=3"
	acc, err := Parse(raw)
	if err != nil {
		t.Fatal(err)
	}
	if acc.Email != "alice@[127.0.0.1]" {
		t.Fatalf("email: got %q", acc.Email)
	}
	if acc.Password != "secret123" {
		t.Fatalf("password: got %q", acc.Password)
	}
	if acc.IMAPAddr() != "127.0.0.1:1143" {
		t.Fatalf("imap addr: got %q", acc.IMAPAddr())
	}
	if acc.SMTPAddr() != "127.0.0.1:2525" {
		t.Fatalf("smtp addr: got %q", acc.SMTPAddr())
	}
	if acc.IMAPSecurity != "plain" || acc.SMTPSecurity != "plain" {
		t.Fatalf("security: imap=%s smtp=%s", acc.IMAPSecurity, acc.SMTPSecurity)
	}
	if acc.ImapCertCheck != 3 {
		t.Fatalf("ic: got %d", acc.ImapCertCheck)
	}
}

func TestParseSlashedScheme(t *testing.T) {
	raw := "dclogin://bob@test/?p=pass&v=1&ih=test&ip=993&is=ssl&sh=test&sp=465&ss=ssl"
	acc, err := Parse(raw)
	if err != nil {
		t.Fatal(err)
	}
	if acc.Email != "bob@test" {
		t.Fatalf("email: got %q", acc.Email)
	}
}

func TestParseWithoutSlashesAndIPv6(t *testing.T) {
	raw := "dclogin:carol@example.org?p=x&v=1&ih=2001:db8::1&ip=993&is=default&sh=smtp.example.org&sp=465&ss=default"
	acc, err := Parse(raw)
	if err != nil {
		t.Fatal(err)
	}
	if acc.IMAPAddr() != "[2001:db8::1]:993" {
		t.Fatalf("ipv6 imap addr: got %q", acc.IMAPAddr())
	}
}

func TestParseErrors(t *testing.T) {
	cases := []string{
		"",
		"https://example.org",
		"dclogin:?p=x&ih=h&ip=993&sh=h&sp=465",
		"dclogin:a@b?ih=h&ip=993&sh=h&sp=465",
		"dclogin:a@b?p=x&sh=h&sp=465",
		"dclogin:a@b?p=x&ih=h&ip=993",
	}
	for _, tc := range cases {
		if _, err := Parse(tc); err == nil {
			t.Errorf("expected error for %q", tc)
		}
	}
}

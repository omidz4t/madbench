package message

import (
	"strings"
	"testing"

	"github.com/ProtonMail/gopenpgp/v3/crypto"
)

func TestBuildEncryptedMIMEAndDecryptRoundTrip(t *testing.T) {
	alice, err := GenerateKey("alice@relay.test")
	if err != nil {
		t.Fatal(err)
	}
	bob, err := GenerateKey("bob@relay.test")
	if err != nil {
		t.Fatal(err)
	}
	bobPub, err := bob.Key.ToPublic()
	if err != nil {
		t.Fatal(err)
	}
	alicePub, err := alice.Key.ToPublic()
	if err != nil {
		t.Fatal(err)
	}

	// Test multi-recipient group encryption (both Alice and Bob can decrypt the same payload).
	msgID, raw, err := BuildEncryptedMIME(
		"alice@relay.test",
		[]string{"bob@relay.test", "alice@relay.test"},
		"...",
		"hello group benchmark",
		[]*crypto.Key{bobPub, alicePub},
	)
	if err != nil {
		t.Fatalf("BuildEncryptedMIME failed: %v", err)
	}
	if !strings.HasPrefix(msgID, "<rp.") || !strings.HasSuffix(msgID, "@relay.test>") {
		t.Fatalf("unexpected msgID: %q", msgID)
	}
	text := string(raw)
	for _, want := range []string{
		"Content-Type: multipart/encrypted; protocol=\"application/pgp-encrypted\"",
		"Content-Type: application/pgp-encrypted",
		"Version: 1",
		"-----BEGIN PGP MESSAGE-----",
		"-----END PGP MESSAGE-----",
		"Chat-Version: 1.0",
	} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing expected MIME marker %q", want)
		}
	}

	// Extract armored PGP block and verify Bob can decrypt it.
	start := strings.Index(text, "-----BEGIN PGP MESSAGE-----")
	end := strings.Index(text, "-----END PGP MESSAGE-----") + len("-----END PGP MESSAGE-----")
	armored := text[start:end]

	pgp := crypto.PGP()
	dec, err := pgp.Decryption().DecryptionKey(bob.Key).New()
	if err != nil {
		t.Fatal(err)
	}
	plain, err := dec.Decrypt([]byte(armored), crypto.Armor)
	if err != nil {
		t.Fatalf("bob failed to decrypt: %v", err)
	}
	if !strings.Contains(string(plain.Bytes()), "hello group benchmark") {
		t.Fatalf("decrypted body mismatch: %q", string(plain.Bytes()))
	}
}

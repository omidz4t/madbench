// Package message constructs RFC 5322 + OpenPGP/MIME (RFC 3156) encrypted messages
// accepted by strict chatmail relays (Chatmail filtermail and Madmail PGP enforcement).
package message

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"strings"
	"time"

	"github.com/ProtonMail/gopenpgp/v3/crypto"
	"github.com/ProtonMail/gopenpgp/v3/profile"
)

// KeyPair holds a Curve25519 OpenPGP keypair for encrypting/decrypting test messages.
type KeyPair struct {
	Key *crypto.Key
}

// GenerateKey creates a fast Curve25519 OpenPGP key for the given email address.
func GenerateKey(email string) (*KeyPair, error) {
	pgp := crypto.PGPWithProfile(profile.RFC4880())
	key, err := pgp.KeyGeneration().AddUserId(email, email).New().GenerateKey()
	if err != nil {
		return nil, fmt.Errorf("generate pgp key: %w", err)
	}
	return &KeyPair{Key: key}, nil
}

// PublicKeyFromArmored parses an ASCII-armored OpenPGP public key (e.g. exported from chatmail/core).
func PublicKeyFromArmored(armored string) (*crypto.Key, error) {
	return crypto.NewKeyFromArmored(armored)
}

// BuildEncryptedMIME constructs a valid RFC 3156 multipart/encrypted OpenPGP/MIME message.
// It supports both 1:1 messages (1 recipient) and group fan-out (multiple recipients sharing
// one encrypted body + K PKESK packets, matching Delta Chat).
func BuildEncryptedMIME(from string, to []string, subject, body string, recipientPubKeys []*crypto.Key) (msgID string, raw []byte, err error) {
	if len(to) == 0 {
		return "", nil, fmt.Errorf("at least one recipient is required")
	}
	if len(recipientPubKeys) == 0 {
		return "", nil, fmt.Errorf("at least one recipient public key is required")
	}

	pgp := crypto.PGP()
	ring, err := crypto.NewKeyRing(recipientPubKeys[0])
	if err != nil {
		return "", nil, fmt.Errorf("init keyring: %w", err)
	}
	for _, k := range recipientPubKeys[1:] {
		if err := ring.AddKey(k); err != nil {
			return "", nil, fmt.Errorf("add recipient key: %w", err)
		}
	}

	enc, err := pgp.Encryption().Recipients(ring).New()
	if err != nil {
		return "", nil, fmt.Errorf("init encryption: %w", err)
	}

	innerMIME := fmt.Sprintf("Content-Type: text/plain; charset=utf-8\r\n\r\n%s\r\n", body)
	pgpMsg, err := enc.Encrypt([]byte(innerMIME))
	if err != nil {
		return "", nil, fmt.Errorf("encrypt payload: %w", err)
	}
	armored, err := pgpMsg.Armor()
	if err != nil {
		return "", nil, fmt.Errorf("armor payload: %w", err)
	}
	// Normalize line endings to CRLF for RFC 5322 wire compliance.
	armored = strings.ReplaceAll(strings.ReplaceAll(armored, "\r\n", "\n"), "\n", "\r\n")

	idHex := randomHex(12)
	domain := "relay.local"
	if _, d, ok := strings.Cut(from, "@"); ok && d != "" {
		domain = d
	}
	msgID = fmt.Sprintf("<rp.%s@%s>", idHex, domain)
	boundary := "rp_bnd_" + randomHex(8)

	var sb strings.Builder
	sb.Grow(len(armored) + 512)
	fmt.Fprintf(&sb, "From: <%s>\r\n", from)
	fmt.Fprintf(&sb, "To: %s\r\n", formatAddrList(to))
	fmt.Fprintf(&sb, "Subject: %s\r\n", subject)
	fmt.Fprintf(&sb, "Date: %s\r\n", time.Now().UTC().Format(time.RFC1123Z))
	fmt.Fprintf(&sb, "Message-ID: %s\r\n", msgID)
	sb.WriteString("Chat-Version: 1.0\r\n")
	sb.WriteString("MIME-Version: 1.0\r\n")
	fmt.Fprintf(&sb, "Content-Type: multipart/encrypted; protocol=\"application/pgp-encrypted\"; boundary=\"%s\"\r\n", boundary)
	sb.WriteString("\r\n")
	fmt.Fprintf(&sb, "--%s\r\n", boundary)
	sb.WriteString("Content-Type: application/pgp-encrypted\r\n")
	sb.WriteString("Content-Description: PGP/MIME version identification\r\n\r\n")
	sb.WriteString("Version: 1\r\n")
	fmt.Fprintf(&sb, "--%s\r\n", boundary)
	sb.WriteString("Content-Type: application/octet-stream; name=\"encrypted.asc\"\r\n")
	sb.WriteString("Content-Disposition: inline; filename=\"encrypted.asc\"\r\n\r\n")
	sb.WriteString(armored)
	if !strings.HasSuffix(armored, "\r\n") {
		sb.WriteString("\r\n")
	}
	fmt.Fprintf(&sb, "--%s--\r\n", boundary)

	return msgID, []byte(sb.String()), nil
}

func formatAddrList(addrs []string) string {
	formatted := make([]string, len(addrs))
	for i, a := range addrs {
		formatted[i] = "<" + strings.TrimSpace(a) + ">"
	}
	return strings.Join(formatted, ", ")
}

func randomHex(nBytes int) string {
	b := make([]byte, nBytes)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

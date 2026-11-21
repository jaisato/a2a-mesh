package auth

import (
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	testIssuer   = "https://auth.mesh.jasato.com/realms/mesh"
	testAudience = "ops-agent"
)

type rsaKey struct {
	kid string
	use string
	alg string
	key *rsa.PrivateKey
}

func newRSAKeySized(t *testing.T, kid, use, alg string, bits int) rsaKey {
	t.Helper()
	k, err := rsa.GenerateKey(rand.Reader, bits)
	if err != nil {
		t.Fatal(err)
	}
	return rsaKey{kid: kid, use: use, alg: alg, key: k}
}

func newRSAKey(t *testing.T, kid, use, alg string) rsaKey {
	t.Helper()
	return newRSAKeySized(t, kid, use, alg, 2048)
}

func (k rsaKey) jwk() map[string]any {
	out := map[string]any{
		"kty": "RSA",
		"kid": k.kid,
		"n":   base64.RawURLEncoding.EncodeToString(k.key.N.Bytes()),
		"e":   base64.RawURLEncoding.EncodeToString(big.NewInt(int64(k.key.E)).Bytes()),
	}
	if k.use != "" {
		out["use"] = k.use
	}
	if k.alg != "" {
		out["alg"] = k.alg
	}
	return out
}

func signToken(t *testing.T, key *rsa.PrivateKey, header, claims map[string]any) string {
	t.Helper()
	hBytes, _ := json.Marshal(header)
	pBytes, _ := json.Marshal(claims)
	hSeg := base64.RawURLEncoding.EncodeToString(hBytes)
	pSeg := base64.RawURLEncoding.EncodeToString(pBytes)
	digest := sha256.Sum256([]byte(hSeg + "." + pSeg))
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return hSeg + "." + pSeg + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func baseClaims(now time.Time) map[string]any {
	return map[string]any{
		"iss":   testIssuer,
		"sub":   "svc-worker-1",
		"azp":   "diagnosis-worker",
		"aud":   testAudience,
		"scope": "a2a:propose_ticket a2a:open_ticket",
		"iat":   now.Add(-5 * time.Second).Unix(),
		"exp":   now.Add(5 * time.Minute).Unix(),
	}
}

func assertAuthCode(t *testing.T, err error, status int, code string) {
	t.Helper()
	var authErr *Error
	if !errors.As(err, &authErr) {
		t.Fatalf("err = %v, want *auth.Error(%d, %q)", err, status, code)
	}
	if authErr.Status != status || authErr.Code != code {
		t.Fatalf("got (%d, %q), want (%d, %q)", authErr.Status, authErr.Code, status, code)
	}
}

func TestVerifierAcceptsValidTokenAndExtractsCaller(t *testing.T) {
	k1 := newRSAKey(t, "k1", "sig", "RS256")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"keys": []any{k1.jwk()}})
	}))
	t.Cleanup(srv.Close)

	now := time.Unix(1795158600, 0)
	v, err := NewVerifier(Config{
		JWKSURL:  srv.URL,
		Issuer:   testIssuer,
		Audience: testAudience,
		Now:      func() time.Time { return now },
	})
	if err != nil {
		t.Fatal(err)
	}
	claims := baseClaims(now)
	claims["aud"] = []string{"other", testAudience}
	tok := signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, claims)
	caller, err := v.VerifyHeader(t.Context(), "Bearer "+tok)
	if err != nil {
		t.Fatal(err)
	}
	if caller.Subject != "svc-worker-1" || caller.ClientID != "diagnosis-worker" ||
		!caller.HasAnyScope("a2a:propose_ticket") || caller.HasAnyScope("a2a:draft_notice") {
		t.Fatalf("caller = %+v", caller)
	}

	// Context helpers round-trip Caller.
	if _, ok := CallerFrom(t.Context()); ok {
		t.Fatal("empty context must have no caller")
	}
	ctx := WithCaller(t.Context(), caller)
	got, ok := CallerFrom(ctx)
	if !ok || got.Subject != caller.Subject {
		t.Fatalf("CallerFrom = %+v, %v", got, ok)
	}

	// client_id and sub fallback when azp is absent.
	c2 := baseClaims(now)
	delete(c2, "azp")
	c2["client_id"] = "alt-client"
	caller2, err := v.VerifyToken(t.Context(), signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, c2))
	if err != nil || caller2.ClientID != "alt-client" {
		t.Fatalf("caller2 = %+v, %v", caller2, err)
	}
	delete(c2, "client_id")
	caller3, err := v.VerifyToken(t.Context(), signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, c2))
	if err != nil || caller3.ClientID != "svc-worker-1" {
		t.Fatalf("caller3 = %+v, %v", caller3, err)
	}
}

func TestVerifierAttackMatrix(t *testing.T) {
	k1 := newRSAKey(t, "k1", "sig", "RS256")
	kEnc := newRSAKey(t, "k-enc", "enc", "RS256")
	kAlg := newRSAKey(t, "k-384", "sig", "RS384")
	kWeak := newRSAKeySized(t, "k-weak", "sig", "RS256", 1024)
	stranger := newRSAKey(t, "k1", "sig", "RS256")
	ecJWK := map[string]any{"kty": "EC", "kid": "k-ec", "use": "sig", "crv": "P-256", "x": "AA", "y": "AA"}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"keys": []any{k1.jwk(), kEnc.jwk(), kAlg.jwk(), kWeak.jwk(), ecJWK},
		})
	}))
	t.Cleanup(srv.Close)

	now := time.Unix(1795158600, 0)
	v, err := NewVerifier(Config{
		JWKSURL:  srv.URL,
		Issuer:   testIssuer,
		Audience: testAudience,
		Now:      func() time.Time { return now },
	})
	if err != nil {
		t.Fatal(err)
	}

	// Header errors.
	for _, tc := range []struct {
		header string
		code   string
	}{
		{"", "missing_bearer"},
		{"   ", "missing_bearer"},
		{"Basic abc", "invalid_scheme"},
		{"Bearer", "invalid_scheme"},
		{"Bearer a b", "token_malformed"},
		{"Bearer not-a-jwt", "token_malformed"},
		{"Bearer a.b.c", "token_malformed"},
	} {
		_, err := v.VerifyHeader(t.Context(), tc.header)
		assertAuthCode(t, err, http.StatusUnauthorized, tc.code)
	}

	// Strict base64url rejects CR/LF in JWT segments.
	validTok := signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, baseClaims(now))
	_, err = v.VerifyToken(t.Context(), validTok[:10]+"\n"+validTok[10:])
	assertAuthCode(t, err, http.StatusUnauthorized, "token_malformed")

	// alg: none, HS256, ES256.
	hNone := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none","kid":"k1"}`))
	pBytes, _ := json.Marshal(baseClaims(now))
	pSeg := base64.RawURLEncoding.EncodeToString(pBytes)
	_, err = v.VerifyToken(t.Context(), hNone+"."+pSeg+".")
	assertAuthCode(t, err, http.StatusUnauthorized, "disallowed_algorithm")

	for _, alg := range []string{"HS256", "ES256"} {
		tok := signToken(t, k1.key, map[string]any{"alg": alg, "kid": "k1"}, baseClaims(now))
		_, err := v.VerifyToken(t.Context(), tok)
		assertAuthCode(t, err, http.StatusUnauthorized, "disallowed_algorithm")
	}

	// Missing kid, unknown kid, bad JWK use/alg/kty, forged signature, claim checks.
	missingExp := baseClaims(now)
	delete(missingExp, "exp")
	missingIat := baseClaims(now)
	delete(missingIat, "iat")
	expired := baseClaims(now)
	expired["exp"] = now.Add(-2 * time.Minute).Unix()
	futureIat := baseClaims(now)
	futureIat["iat"] = now.Add(2 * time.Minute).Unix()
	futureNbf := baseClaims(now)
	futureNbf["nbf"] = now.Add(2 * time.Minute).Unix()
	overflowExp := baseClaims(now)
	overflowExp["exp"] = 1e20
	wrongIss := baseClaims(now)
	wrongIss["iss"] = "https://evil.invalid/realms/mesh"
	wrongAud := baseClaims(now)
	wrongAud["aud"] = "comms-agent"
	blankSub := baseClaims(now)
	blankSub["sub"] = "   "

	for _, tc := range []struct {
		name string
		tok  string
		code string
	}{
		{"missing kid", signToken(t, k1.key, map[string]any{"alg": "RS256"}, baseClaims(now)), "missing_kid"},
		{"unknown kid", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "nope"}, baseClaims(now)), "unknown_kid"},
		{"invalid jwk use", signToken(t, kEnc.key, map[string]any{"alg": "RS256", "kid": "k-enc"}, baseClaims(now)), "invalid_jwk_use"},
		{"jwk alg mismatch", signToken(t, kAlg.key, map[string]any{"alg": "RS256", "kid": "k-384"}, baseClaims(now)), "jwk_alg_mismatch"},
		{"weak rsa key", signToken(t, kWeak.key, map[string]any{"alg": "RS256", "kid": "k-weak"}, baseClaims(now)), "invalid_token"},
		{"non rsa jwk", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k-ec"}, baseClaims(now)), "invalid_token"},
		{"forged signature", signToken(t, stranger.key, map[string]any{"alg": "RS256", "kid": "k1"}, baseClaims(now)), "invalid_token"},
		{"wrong issuer", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, wrongIss), "invalid_issuer"},
		{"wrong audience", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, wrongAud), "invalid_audience"},
		{"missing exp", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, missingExp), "invalid_token"},
		{"missing iat", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, missingIat), "invalid_token"},
		{"overflow exp", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, overflowExp), "invalid_token"},
		{"expired", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, expired), "token_expired"},
		{"future iat", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, futureIat), "token_not_yet_valid"},
		{"future nbf", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, futureNbf), "token_not_yet_valid"},
		{"blank sub", signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, blankSub), "missing_subject"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := v.VerifyToken(t.Context(), tc.tok)
			assertAuthCode(t, err, http.StatusUnauthorized, tc.code)
		})
	}
}

func TestVerifierRateLimitsRefreshRotatesAndFailsClosedOnOutage(t *testing.T) {
	k1 := newRSAKey(t, "k1", "sig", "RS256")
	k2 := newRSAKey(t, "k2", "sig", "RS256")
	var (
		calls  atomic.Int32
		status atomic.Int32
		rotate atomic.Bool
	)
	status.Store(http.StatusOK)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		if code := int(status.Load()); code != http.StatusOK {
			w.WriteHeader(code)
			return
		}
		keys := []any{k1.jwk()}
		if rotate.Load() {
			keys = append(keys, k2.jwk())
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"keys": keys})
	}))
	t.Cleanup(srv.Close)

	now := time.Unix(1795158600, 0)
	v, err := NewVerifier(Config{
		JWKSURL:            srv.URL,
		Issuer:             testIssuer,
		Audience:           testAudience,
		JWKSTTL:            5 * time.Minute,
		UnknownKidInterval: 5 * time.Second,
		Now:                func() time.Time { return now },
	})
	if err != nil {
		t.Fatal(err)
	}

	if _, err := v.VerifyToken(t.Context(), signToken(t, k1.key, map[string]any{"alg": "RS256", "kid": "k1"}, baseClaims(now))); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 1 {
		t.Fatalf("calls = %d, want 1", calls.Load())
	}

	// Unknown kid inside 5s interval must NOT hit JWKS again.
	now = now.Add(2 * time.Second)
	_, err = v.VerifyToken(t.Context(), signToken(t, k2.key, map[string]any{"alg": "RS256", "kid": "k2"}, baseClaims(now)))
	assertAuthCode(t, err, http.StatusUnauthorized, "unknown_kid")
	if calls.Load() != 1 {
		t.Fatalf("rate limit failed: calls = %d, want 1", calls.Load())
	}

	// Failed unknown-kid refresh during IdP outage still enforces the 5s cooldown.
	status.Store(http.StatusServiceUnavailable)
	now = now.Add(4 * time.Second)
	_, err = v.VerifyToken(t.Context(), signToken(t, k2.key, map[string]any{"alg": "RS256", "kid": "k2"}, baseClaims(now)))
	assertAuthCode(t, err, http.StatusUnauthorized, "jwks_unavailable")
	if calls.Load() != 2 {
		t.Fatalf("calls = %d, want 2", calls.Load())
	}
	now = now.Add(time.Second)
	_, err = v.VerifyToken(t.Context(), signToken(t, k2.key, map[string]any{"alg": "RS256", "kid": "k2"}, baseClaims(now)))
	assertAuthCode(t, err, http.StatusUnauthorized, "unknown_kid")
	if calls.Load() != 2 {
		t.Fatalf("outage cooldown failed: calls = %d, want 2", calls.Load())
	}
	status.Store(http.StatusOK)

	// After 5s, key rotation refreshes JWKS and verifies k2.
	rotate.Store(true)
	now = now.Add(5 * time.Second)
	if _, err := v.VerifyToken(t.Context(), signToken(t, k2.key, map[string]any{"alg": "RS256", "kid": "k2"}, baseClaims(now))); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 3 {
		t.Fatalf("calls = %d, want 3", calls.Load())
	}

	// After TTL, 503 fails closed with jwks_unavailable.
	status.Store(http.StatusServiceUnavailable)
	now = now.Add(6 * time.Minute)
	_, err = v.VerifyToken(t.Context(), signToken(t, k2.key, map[string]any{"alg": "RS256", "kid": "k2"}, baseClaims(now)))
	assertAuthCode(t, err, http.StatusUnauthorized, "jwks_unavailable")
}

func TestNewVerifierValidatesConfigAndErrorHelpers(t *testing.T) {
	for name, cfg := range map[string]Config{
		"bad jwks url":      {JWKSURL: "ftp://x", Issuer: testIssuer, Audience: testAudience},
		"bad issuer":        {JWKSURL: "http://kc/certs", Issuer: "not-a-url", Audience: testAudience},
		"empty audience":    {JWKSURL: "http://kc/certs", Issuer: testIssuer, Audience: " "},
		"negative ttl":      {JWKSURL: "http://kc/certs", Issuer: testIssuer, Audience: testAudience, JWKSTTL: -time.Second},
		"negative interval": {JWKSURL: "http://kc/certs", Issuer: testIssuer, Audience: testAudience, UnknownKidInterval: -time.Second},
		"negative skew":     {JWKSURL: "http://kc/certs", Issuer: testIssuer, Audience: testAudience, ClockSkew: -time.Second},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := NewVerifier(cfg); err == nil {
				t.Fatal("want error")
			}
		})
	}
	if got := (&Error{Status: 401, Code: "missing_bearer"}).WWWAuthenticate(); !strings.Contains(got, `realm="a2a-mesh"`) {
		t.Fatalf("401 header = %q", got)
	}
	if got := (&Error{Status: 403, Code: "insufficient_scope"}).WWWAuthenticate(); !strings.Contains(got, `insufficient_scope`) {
		t.Fatalf("403 header = %q", got)
	}
	if got := (&Error{Status: 401, Code: "x"}).Error(); got != "x" {
		t.Fatalf("Error() = %q", got)
	}
}

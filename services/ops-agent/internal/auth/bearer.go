// Package auth verifies incoming Keycloak RS256 OAuth2 Bearer access tokens using only the Go
// standard library (crypto/rsa, crypto/sha256, encoding/base64, encoding/json, net/http) and
// carries the verified caller identity on request contexts.
package auth

import (
	"context"
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"math"
	"math/big"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const (
	defaultJWKSTTL            = 5 * time.Minute
	defaultUnknownKidInterval = 5 * time.Second
	defaultClockSkew          = 30 * time.Second
	defaultHTTPTimeout        = 10 * time.Second
	maxTokenLen               = 16384
	maxJWKSBytes              = 256 << 10
	minRSABits                = 2048
	minUnixSeconds            = -62135596800 // 0001-01-01T00:00:00Z
	maxUnixSeconds            = 253402300799 // 9999-12-31T23:59:59Z
)

var b64 = base64.RawURLEncoding.Strict()

// Error is a typed OAuth2 authentication (401) or authorization (403) failure carrying a fixed
// machine code. It never echoes tokens, headers or raw claims.
type Error struct {
	Status int
	Code   string
}

func (e *Error) Error() string { return e.Code }

// WWWAuthenticate returns the RFC 6750 challenge header for this auth failure.
func (e *Error) WWWAuthenticate() string {
	if e.Status == http.StatusForbidden {
		return `Bearer error="insufficient_scope"`
	}
	return `Bearer realm="a2a-mesh"`
}

// Caller is the verified OAuth2 service identity extracted from an RS256 access token.
type Caller struct {
	Subject  string
	ClientID string
	Scopes   map[string]bool
}

// HasAnyScope reports whether the caller holds at least one scope in required.
func (c Caller) HasAnyScope(required ...string) bool {
	for _, scope := range required {
		if c.Scopes[scope] {
			return true
		}
	}
	return false
}

type callerKey struct{}

// WithCaller returns a child context carrying caller.
func WithCaller(ctx context.Context, caller Caller) context.Context {
	return context.WithValue(ctx, callerKey{}, caller)
}

// CallerFrom returns the verified caller from ctx, if present.
func CallerFrom(ctx context.Context) (Caller, bool) {
	caller, ok := ctx.Value(callerKey{}).(Caller)
	return caller, ok
}

// Config configures a Bearer JWT Verifier.
type Config struct {
	JWKSURL            string
	Issuer             string
	Audience           string
	JWKSTTL            time.Duration
	UnknownKidInterval time.Duration
	ClockSkew          time.Duration
	Now                func() time.Time
	HTTPClient         *http.Client
}

type jwkEntry struct {
	kty string
	use string
	alg string
	pub *rsa.PublicKey
}

// Verifier verifies incoming RS256 Bearer tokens against a cached realm JWKS.
type Verifier struct {
	jwksURL            string
	issuer             string
	audience           string
	jwksTTL            time.Duration
	unknownKidInterval time.Duration
	clockSkew          time.Duration
	now                func() time.Time
	client             *http.Client

	mu          sync.Mutex
	keys        map[string]jwkEntry
	expires     time.Time
	lastRefresh time.Time
}

// NewVerifier validates cfg and constructs a Verifier.
func NewVerifier(cfg Config) (*Verifier, error) {
	if err := validateHTTPURL("jwks url", cfg.JWKSURL); err != nil {
		return nil, err
	}
	if err := validateHTTPURL("issuer", cfg.Issuer); err != nil {
		return nil, err
	}
	audience := strings.TrimSpace(cfg.Audience)
	if audience == "" {
		return nil, errors.New("auth: audience is required")
	}
	ttl := cfg.JWKSTTL
	if ttl == 0 {
		ttl = defaultJWKSTTL
	}
	if ttl < 0 {
		return nil, errors.New("auth: jwks ttl must be positive")
	}
	interval := cfg.UnknownKidInterval
	if interval == 0 {
		interval = defaultUnknownKidInterval
	}
	if interval < 0 {
		return nil, errors.New("auth: unknown kid refresh interval must not be negative")
	}
	skew := cfg.ClockSkew
	if skew == 0 {
		skew = defaultClockSkew
	}
	if skew < 0 {
		return nil, errors.New("auth: clock skew must not be negative")
	}
	now := cfg.Now
	if now == nil {
		now = time.Now
	}
	client := cfg.HTTPClient
	if client == nil {
		client = &http.Client{
			Timeout: defaultHTTPTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}
	}
	return &Verifier{
		jwksURL:            cfg.JWKSURL,
		issuer:             strings.TrimSuffix(strings.TrimSpace(cfg.Issuer), "/"),
		audience:           audience,
		jwksTTL:            ttl,
		unknownKidInterval: interval,
		clockSkew:          skew,
		now:                now,
		client:             client,
	}, nil
}

func validateHTTPURL(name, raw string) error {
	trimmed := strings.TrimSpace(raw)
	u, err := url.Parse(trimmed)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" ||
		u.RawQuery != "" || u.Fragment != "" || u.User != nil {
		return errors.New("auth: " + name + " must be an http(s) URL without query, fragment or credentials")
	}
	return nil
}

// VerifyHeader parses and verifies an HTTP Authorization header value.
func (v *Verifier) VerifyHeader(ctx context.Context, authorization string) (Caller, error) {
	trimmed := strings.TrimSpace(authorization)
	if trimmed == "" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "missing_bearer"}
	}
	fields := strings.Fields(trimmed)
	if len(fields) < 2 || !strings.EqualFold(fields[0], "bearer") {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_scheme"}
	}
	if len(fields) != 2 {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	return v.VerifyToken(ctx, fields[1])
}

// VerifyToken verifies a compact RS256 JWT against the realm JWKS and returns the caller.
func (v *Verifier) VerifyToken(ctx context.Context, token string) (Caller, error) {
	if len(token) == 0 || len(token) > maxTokenLen || strings.ContainsAny(token, " \t\r\n") {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	rawHeader, err := decodeSegment(parts[0])
	if err != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	var header struct {
		Alg string `json:"alg"`
		Kid string `json:"kid"`
	}
	if json.Unmarshal(rawHeader, &header) != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	if header.Alg != "RS256" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "disallowed_algorithm"}
	}
	if strings.TrimSpace(header.Kid) == "" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "missing_kid"}
	}
	entry, err := v.lookupKey(ctx, header.Kid)
	if err != nil {
		return Caller{}, err
	}
	if entry.use != "" && entry.use != "sig" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_jwk_use"}
	}
	if entry.alg != "" && entry.alg != "RS256" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "jwk_alg_mismatch"}
	}
	if entry.kty != "RSA" || entry.pub == nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
	}
	sig, err := decodeSegment(parts[2])
	if err != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if rsa.VerifyPKCS1v15(entry.pub, crypto.SHA256, digest[:], sig) != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
	}
	rawPayload, err := decodeSegment(parts[1])
	if err != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	var claims jwtClaims
	if json.Unmarshal(rawPayload, &claims) != nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_malformed"}
	}
	return v.validateClaims(claims)
}

func (v *Verifier) validateClaims(claims jwtClaims) (Caller, error) {
	if strings.TrimSuffix(claims.Iss, "/") != v.issuer {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_issuer"}
	}
	if !claims.Aud.contains(v.audience) {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_audience"}
	}
	if claims.Exp == nil || claims.Iat == nil {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
	}
	exp, ok := parseUnixFloat(*claims.Exp)
	if !ok {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
	}
	iat, ok := parseUnixFloat(*claims.Iat)
	if !ok {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
	}
	now := v.now()
	if now.After(exp.Add(v.clockSkew)) {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_expired"}
	}
	if now.Before(iat.Add(-v.clockSkew)) {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_not_yet_valid"}
	}
	if claims.Nbf != nil {
		nbf, ok := parseUnixFloat(*claims.Nbf)
		if !ok {
			return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "invalid_token"}
		}
		if now.Before(nbf.Add(-v.clockSkew)) {
			return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "token_not_yet_valid"}
		}
	}
	sub := strings.TrimSpace(claims.Sub)
	if sub == "" {
		return Caller{}, &Error{Status: http.StatusUnauthorized, Code: "missing_subject"}
	}
	clientID := strings.TrimSpace(claims.Azp)
	if clientID == "" {
		clientID = strings.TrimSpace(claims.ClientID)
	}
	if clientID == "" {
		clientID = sub
	}
	scopes := map[string]bool{}
	for _, s := range strings.Fields(claims.Scope) {
		scopes[s] = true
	}
	return Caller{Subject: sub, ClientID: clientID, Scopes: scopes}, nil
}

func (v *Verifier) lookupKey(ctx context.Context, kid string) (jwkEntry, error) {
	v.mu.Lock()
	defer v.mu.Unlock()
	now := v.now()
	expired := v.keys == nil || !now.Before(v.expires)
	_, ok := v.keys[kid]
	refreshAllowed := v.lastRefresh.IsZero() || now.Sub(v.lastRefresh) >= v.unknownKidInterval
	if expired || (!ok && refreshAllowed) {
		if err := v.refreshLocked(ctx); err != nil {
			return jwkEntry{}, err
		}
	}
	entry, ok := v.keys[kid]
	if !ok {
		return jwkEntry{}, &Error{Status: http.StatusUnauthorized, Code: "unknown_kid"}
	}
	return entry, nil
}

func (v *Verifier) refreshLocked(ctx context.Context) error {
	// Rate-limit unknown-kid retries during IdP outages as well as after successful refreshes.
	defer func() { v.lastRefresh = v.now() }()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, v.jwksURL, nil)
	if err != nil {
		return &Error{Status: http.StatusUnauthorized, Code: "jwks_unavailable"}
	}
	req.Header.Set("Accept", "application/json")
	resp, err := v.client.Do(req)
	if err != nil {
		return &Error{Status: http.StatusUnauthorized, Code: "jwks_unavailable"}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return &Error{Status: http.StatusUnauthorized, Code: "jwks_unavailable"}
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxJWKSBytes))
	if err != nil {
		return &Error{Status: http.StatusUnauthorized, Code: "jwks_unavailable"}
	}
	var doc struct {
		Keys []struct {
			Kty string `json:"kty"`
			Use string `json:"use"`
			Alg string `json:"alg"`
			Kid string `json:"kid"`
			N   string `json:"n"`
			E   string `json:"e"`
		} `json:"keys"`
	}
	if json.Unmarshal(body, &doc) != nil {
		return &Error{Status: http.StatusUnauthorized, Code: "jwks_unavailable"}
	}
	loaded := make(map[string]jwkEntry, len(doc.Keys))
	for _, k := range doc.Keys {
		if strings.TrimSpace(k.Kid) == "" {
			continue
		}
		entry := jwkEntry{kty: k.Kty, use: k.Use, alg: k.Alg}
		if k.Kty == "RSA" {
			if pub, err := parseRSAPublicKey(k.N, k.E); err == nil {
				entry.pub = pub
			}
		}
		loaded[k.Kid] = entry
	}
	now := v.now()
	v.keys = loaded
	v.expires = now.Add(v.jwksTTL)
	return nil
}

func parseRSAPublicKey(nEnc, eEnc string) (*rsa.PublicKey, error) {
	nBytes, err := decodeSegment(nEnc)
	if err != nil || len(nBytes) == 0 {
		return nil, errors.New("bad modulus")
	}
	n := new(big.Int).SetBytes(nBytes)
	if n.BitLen() < minRSABits {
		return nil, errors.New("modulus too small")
	}
	eBytes, err := decodeSegment(eEnc)
	if err != nil || len(eBytes) == 0 || len(eBytes) > 4 {
		return nil, errors.New("bad exponent")
	}
	var e uint64
	for _, b := range eBytes {
		e = (e << 8) | uint64(b)
	}
	if e < 3 || e%2 == 0 || e > math.MaxInt32 {
		return nil, errors.New("invalid exponent")
	}
	return &rsa.PublicKey{N: n, E: int(e)}, nil
}

// decodeSegment strictly decodes an unpadded base64url segment, rejecting CR/LF which Go's
// standard base64 decoder would otherwise ignore.
func decodeSegment(seg string) ([]byte, error) {
	if seg == "" || strings.ContainsAny(seg, "\r\n") {
		return nil, errors.New("invalid base64url segment")
	}
	return b64.DecodeString(seg)
}

type audienceClaim []string

func (a *audienceClaim) UnmarshalJSON(data []byte) error {
	var single string
	if json.Unmarshal(data, &single) == nil {
		*a = audienceClaim{single}
		return nil
	}
	var many []string
	if err := json.Unmarshal(data, &many); err != nil {
		return err
	}
	*a = audienceClaim(many)
	return nil
}

func (a audienceClaim) contains(target string) bool {
	for _, item := range a {
		if item == target {
			return true
		}
	}
	return false
}

type jwtClaims struct {
	Iss      string        `json:"iss"`
	Sub      string        `json:"sub"`
	Aud      audienceClaim `json:"aud"`
	Azp      string        `json:"azp"`
	ClientID string        `json:"client_id"`
	Scope    string        `json:"scope"`
	Exp      *float64      `json:"exp"`
	Iat      *float64      `json:"iat"`
	Nbf      *float64      `json:"nbf"`
}

func parseUnixFloat(sec float64) (time.Time, bool) {
	if math.IsNaN(sec) || math.IsInf(sec, 0) || sec < minUnixSeconds || sec > maxUnixSeconds {
		return time.Time{}, false
	}
	whole, frac := math.Modf(sec)
	return time.Unix(int64(whole), int64(frac*1e9)), true
}

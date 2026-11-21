// Package contracts validates and hashes the mesh's JSON Schema contracts.
//
// The schemas are the repository's contracts/*.schema.json, embedded from a byte-identical copy in
// schemas/ (Go cannot embed files outside its module): `make contracts-sync` refreshes the copy and
// `make lint` fails when it drifts. Contract names drop the suffix, e.g. "incident.v1".
package contracts

import (
	"bytes"
	"cmp"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/gowebpki/jcs"
	"github.com/santhosh-tekuri/jsonschema/v6"
)

// BaseURI prefixes every contract $id. It is an identifier only: nothing is ever fetched.
const BaseURI = "https://mesh.jasato.com/contracts/"

const suffix = ".schema.json"

//go:embed schemas/*.schema.json
var embedded embed.FS

// Violation is one broken rule: an RFC 6901 pointer into the instance ("" is the root) and the
// failing keyword.
type Violation struct {
	Pointer string
	Keyword string
}

// Error reports why an instance broke a contract. It never echoes instance values: they are
// untrusted. A document the strict parser refuses is one "json" violation at the root whose Cause
// wraps ErrNotCanonical.
type Error struct {
	Contract   string
	Violations []Violation
	Cause      error
}

func (e *Error) Unwrap() error { return e.Cause }

func (e *Error) Error() string {
	parts := make([]string, len(e.Violations))
	for i, v := range e.Violations {
		parts[i] = cmp.Or(v.Pointer, "/") + ": " + v.Keyword
	}
	return e.Contract + " rejected: " + strings.Join(parts, "; ")
}

// Validator holds every compiled contract.
type Validator struct {
	schemas map[string]*jsonschema.Schema
}

// New compiles the embedded contracts.
func New() (*Validator, error) {
	schemas, _ := fs.Sub(embedded, "schemas") // cannot fail: the directory is embedded
	return Load(schemas)
}

// Load compiles every *.schema.json at the root of fsys, resolving $refs only among them.
func Load(fsys fs.FS) (*Validator, error) {
	files, _ := fs.Glob(fsys, "*"+suffix) // the pattern is constant and valid
	if len(files) == 0 {
		return nil, errors.New("contracts: no *" + suffix + " found")
	}
	compiler := jsonschema.NewCompiler()
	compiler.DefaultDraft(jsonschema.Draft2020)
	compiler.AssertFormat()
	compiler.UseLoader(noNetwork{})
	for _, file := range files {
		data, err := fs.ReadFile(fsys, file)
		if err != nil {
			return nil, fmt.Errorf("contracts: %w", err)
		}
		doc, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
		if err != nil {
			return nil, fmt.Errorf("contracts: %s: %w", file, err)
		}
		if err := compiler.AddResource(BaseURI+file, doc); err != nil {
			return nil, fmt.Errorf("contracts: %s: %w", file, err)
		}
	}
	v := &Validator{schemas: make(map[string]*jsonschema.Schema, len(files))}
	for _, file := range files {
		schema, err := compiler.Compile(BaseURI + file)
		if err != nil {
			return nil, fmt.Errorf("contracts: %w", err)
		}
		v.schemas[strings.TrimSuffix(file, suffix)] = schema
	}
	return v, nil
}

// noNetwork refuses every $ref that is not one of the added resources.
type noNetwork struct{}

func (noNetwork) Load(url string) (any, error) {
	return nil, errors.New("contracts: refusing to load " + url)
}

// Names lists the compiled contracts in order.
func (v *Validator) Names() []string {
	names := make([]string, 0, len(v.schemas))
	for name := range v.schemas {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

// Validate checks a JSON document against contract name, after the strict parser rules every
// language shares (see checkJSON). A broken rule is an *Error; an unknown contract is a plain error.
func (v *Validator) Validate(name string, data []byte) error {
	schema, ok := v.schemas[name]
	if !ok {
		return fmt.Errorf("contracts: unknown contract %q", name)
	}
	if err := checkJSON(data); err != nil {
		return &Error{Contract: name, Violations: []Violation{{Pointer: "", Keyword: "json"}}, Cause: err}
	}
	instance, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
	if err != nil { // unreachable after checkJSON; kept so a parser difference fails closed
		return fmt.Errorf("contracts: %s: %w", name, err)
	}
	var invalid *jsonschema.ValidationError
	if err := schema.Validate(instance); errors.As(err, &invalid) {
		found := leaves(invalid, nil)
		slices.SortFunc(found, func(a, b Violation) int {
			return strings.Compare(a.Pointer+"\x00"+a.Keyword, b.Pointer+"\x00"+b.Keyword)
		})
		return &Error{Contract: name, Violations: slices.Compact(found)}
	}
	return nil
}

func leaves(e *jsonschema.ValidationError, out []Violation) []Violation {
	if len(e.Causes) == 0 {
		return append(out, Violation{Pointer: pointer(e.InstanceLocation), Keyword: keyword(e.ErrorKind)})
	}
	for _, cause := range e.Causes {
		out = leaves(cause, out)
	}
	return out
}

func keyword(k jsonschema.ErrorKind) string {
	if path := k.KeywordPath(); len(path) > 0 {
		return path[len(path)-1]
	}
	return "not" // *kind.Not: the only path-less leaf that decoded JSON can hit in these schemas
}

var escaper = strings.NewReplacer("~", "~0", "/", "~1")

func pointer(tokens []string) string {
	var b strings.Builder
	for _, token := range tokens {
		b.WriteString("/" + escaper.Replace(token))
	}
	return b.String()
}

// Decode validates data against contract name and only then unmarshals it into T. Integral
// numbers written with a fraction or exponent (20.0, 1.5E+2) are integers for JSON Schema, Python
// and Java, so they are rewritten as integers to fit Go integer fields; checkJSON has already made
// them exact.
func Decode[T any](v *Validator, name string, data []byte) (T, error) {
	var out T
	if err := v.Validate(name, data); err != nil {
		return out, err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var tree any
	if err := decoder.Decode(&tree); err != nil {
		return out, err
	}
	normalised, err := json.Marshal(integral(tree))
	if err != nil {
		return out, err
	}
	return out, json.Unmarshal(normalised, &out)
}

func integral(value any) any {
	switch value := value.(type) {
	case map[string]any:
		for key, item := range value {
			value[key] = integral(item)
		}
	case []any:
		for i, item := range value {
			value[i] = integral(item)
		}
	case json.Number:
		if f, err := value.Float64(); err == nil && f == math.Trunc(f) && strings.ContainsAny(string(value), ".eE") {
			return json.Number(strconv.FormatInt(int64(f), 10))
		}
	}
	return value
}

// ErrNotCanonical marks JSON that the strict parser refuses, in Validate and CanonicalSHA256 alike,
// because the three languages would not read it identically or its canonical form would not
// identify it exactly (so a payload could change after approval and still match its hash).
var ErrNotCanonical = errors.New("contracts: not exactly readable JSON")

// The parser limits all three languages enforce before validating or hashing.
const (
	MaxDocumentBytes = 128 << 10
	MaxDepth         = 32
	MaxNumberLength  = 100
	maxSafeInteger   = 1<<53 - 1
)

func notCanonical(reason string) error {
	return fmt.Errorf("%w: %s", ErrNotCanonical, reason)
}

// CanonicalSHA256 is the lowercase hex SHA-256 of the RFC 8785 (JCS) form of a JSON document: the
// payload_sha256 that approval tokens bind. It applies the strict parser rules first, so it fails
// with ErrNotCanonical exactly where the Python and Java implementations do.
func CanonicalSHA256(data []byte) (string, error) {
	if err := checkJSON(data); err != nil {
		return "", err
	}
	canonical, err := jcs.Transform(data)
	if err != nil { // checkJSON refuses everything jcs refuses; this keeps a difference fail-closed
		return "", notCanonical("refused by the JCS encoder")
	}
	sum := sha256.Sum256(canonical)
	return hex.EncodeToString(sum[:]), nil
}

// CheckJSON applies the strict parser rules (see checkJSON) to a document that is not a contract,
// such as a JWS header: ErrNotCanonical for duplicate keys, invalid UTF-8 and the rest.
func CheckJSON(data []byte) error { return checkJSON(data) }

type frame struct {
	object, wantKey bool
	keys            map[string]struct{}
}

// checkJSON enforces the parser rules: at most MaxDocumentBytes of valid UTF-8, a single value,
// nesting at most MaxDepth, number literals at most MaxNumberLength characters and exact (see
// exact), no unpaired surrogate escapes and no duplicate keys. encoding/json alone would replace
// invalid UTF-8 and lone surrogates with U+FFFD and keep the last duplicate, so it is checked here.
func checkJSON(data []byte) error {
	switch {
	case len(data) > MaxDocumentBytes:
		return notCanonical("document larger than 128 KiB")
	case !utf8.Valid(data):
		return notCanonical("invalid UTF-8")
	case loneSurrogate(data):
		return notCanonical("unpaired surrogate escape")
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var stack []frame
	values := 0
	for {
		token, err := decoder.Token()
		if errors.Is(err, io.EOF) && values == 1 && len(stack) == 0 {
			return nil
		}
		if err != nil {
			return notCanonical("malformed JSON")
		}
		if len(stack) == 0 {
			if values++; values > 1 {
				return notCanonical("data after the JSON value")
			}
		}
		var top *frame
		if len(stack) > 0 {
			top = &stack[len(stack)-1]
		}
		key, isString := token.(string)
		if top != nil && top.object && top.wantKey && isString {
			if _, seen := top.keys[key]; seen {
				return notCanonical("duplicate key")
			}
			top.keys[key], top.wantKey = struct{}{}, false
			continue
		}
		if top != nil && top.object {
			top.wantKey = true
		}
		switch token := token.(type) {
		case json.Delim:
			if token == '}' || token == ']' {
				stack = stack[:len(stack)-1]
			} else if stack = append(stack, frame{object: token == '{', wantKey: true, keys: map[string]struct{}{}}); len(stack) > MaxDepth {
				return notCanonical("nested deeper than 32")
			}
		case json.Number:
			if len(token) > MaxNumberLength || !exact(string(token)) {
				return notCanonical(fmt.Sprintf("number ending at byte %d is not exact", decoder.InputOffset()))
			}
		}
	}
}

// loneSurrogate reports a \uD800-\uDFFF escape that is not a high surrogate immediately followed
// by a low one. Backslashes only occur inside strings in valid JSON; the decoder rejects the rest.
func loneSurrogate(data []byte) bool {
	unit := func(at int) int {
		if at+6 > len(data) || data[at] != '\\' || data[at+1] != 'u' {
			return -1
		}
		value, err := strconv.ParseUint(string(data[at+2:at+6]), 16, 16)
		if err != nil {
			return -1
		}
		return int(value)
	}
	for i := 0; i < len(data); i++ {
		if data[i] != '\\' {
			continue
		}
		code := unit(i)
		switch {
		case code >= 0xDC00 && code <= 0xDFFF:
			return true
		case code >= 0xD800 && code <= 0xDBFF:
			if low := unit(i + 6); low < 0xDC00 || low > 0xDFFF {
				return true
			}
			i += 11
		default:
			i++ // skip the escaped character, so \\ never starts another escape
		}
	}
	return false
}

// exact reports whether a JSON number lies within ±(2^53 − 1) and denotes exactly the value of its
// canonical (ES6 shortest round-trip) form.
func exact(number string) bool {
	f, err := strconv.ParseFloat(number, 64)
	if err != nil || math.Abs(f) > maxSafeInteger {
		return false
	}
	canonical, _ := jcs.NumberToJSON(f) // f is finite here
	written, ok := decimal(number)
	want, _ := decimal(canonical) // NumberToJSON never writes an out-of-range exponent
	return ok && written == want
}

// decimal reduces a JSON number to sign, significant digits and exponent, so equal values compare
// equal as strings without arbitrary-precision arithmetic (a hostile 1e-999999999 stays cheap).
func decimal(number string) (string, bool) {
	sign, number := "", strings.ToLower(number)
	if rest, negative := strings.CutPrefix(number, "-"); negative {
		sign, number = "-", rest
	}
	mantissa, exponent, hasExponent := strings.Cut(number, "e")
	exp := 0
	if hasExponent {
		var err error
		if exp, err = strconv.Atoi(exponent); err != nil {
			return "", false
		}
	}
	whole, fraction, _ := strings.Cut(mantissa, ".")
	digits := strings.TrimLeft(whole+fraction, "0")
	significant := strings.TrimRight(digits, "0")
	if significant == "" {
		return "0", true
	}
	exp += len(digits) - len(significant) - len(fraction)
	return sign + significant + "e" + strconv.Itoa(exp), true
}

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
	"io/fs"
	"slices"
	"strings"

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
// untrusted.
type Error struct {
	Contract   string
	Violations []Violation
}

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

// Validate checks a JSON document against contract name. A broken rule is an *Error; malformed
// JSON or an unknown contract is a plain error.
func (v *Validator) Validate(name string, data []byte) error {
	schema, ok := v.schemas[name]
	if !ok {
		return fmt.Errorf("contracts: unknown contract %q", name)
	}
	instance, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
	if err != nil {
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

// Decode validates data against contract name and only then unmarshals it into T.
func Decode[T any](v *Validator, name string, data []byte) (T, error) {
	var out T
	if err := v.Validate(name, data); err != nil {
		return out, err
	}
	return out, json.Unmarshal(data, &out)
}

// CanonicalSHA256 is the lowercase hex SHA-256 of the RFC 8785 (JCS) form of a JSON document: the
// payload_sha256 that approval tokens bind. Duplicate object keys are an error.
func CanonicalSHA256(data []byte) (string, error) {
	canonical, err := jcs.Transform(data)
	if err != nil {
		return "", fmt.Errorf("contracts: canonical json: %w", err)
	}
	sum := sha256.Sum256(canonical)
	return hex.EncodeToString(sum[:]), nil
}

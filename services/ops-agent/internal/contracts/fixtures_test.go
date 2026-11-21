package contracts

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// The cross-language suite: Python and Java make the same assertions on the same files.
var fixtures = filepath.Join("..", "..", "..", "..", "contracts", "fixtures")

func newValidator(t *testing.T) *Validator {
	t.Helper()
	v, err := New()
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return v
}

func fixtureFiles(t *testing.T, pattern string) []string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(fixtures, pattern))
	if err != nil || len(files) == 0 {
		t.Fatalf("no fixtures match %s: %v", pattern, err)
	}
	return files
}

func readFile(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func contractOf(path string) string {
	return filepath.Base(filepath.Dir(filepath.Dir(path)))
}

func TestFixturesValidAreAccepted(t *testing.T) {
	v := newValidator(t)
	for _, path := range fixtureFiles(t, "*.v[0-9]*/valid/*.json") {
		t.Run(strings.TrimPrefix(path, fixtures), func(t *testing.T) {
			if err := v.Validate(contractOf(path), readFile(t, path)); err != nil {
				t.Fatalf("rejected: %v", err)
			}
		})
	}
}

func TestFixturesInvalidAreRejected(t *testing.T) {
	v := newValidator(t)
	for _, path := range fixtureFiles(t, "*.v[0-9]*/invalid/*.json") {
		t.Run(strings.TrimPrefix(path, fixtures), func(t *testing.T) {
			var contractErr *Error
			if err := v.Validate(contractOf(path), readFile(t, path)); !errors.As(err, &contractErr) {
				t.Fatalf("want a contract violation, got %v", err)
			}
		})
	}
}

func TestFixturesParserRules(t *testing.T) {
	for _, path := range fixtureFiles(t, "json/*/*.json") {
		t.Run(strings.TrimPrefix(path, fixtures), func(t *testing.T) {
			_, err := CanonicalSHA256(readFile(t, path))
			if valid := filepath.Base(filepath.Dir(path)) == "valid"; valid != (err == nil) || (!valid && !errors.Is(err, ErrNotCanonical)) {
				t.Fatalf("valid fixture = %v, got %v", valid, err)
			}
		})
	}
}

func TestFixturesCoverEveryEmbeddedContract(t *testing.T) {
	var dirs []string
	for _, path := range fixtureFiles(t, "*.v[0-9]*") {
		dirs = append(dirs, filepath.Base(path))
	}
	names := newValidator(t).Names()
	sort.Strings(dirs)
	if strings.Join(dirs, ",") != strings.Join(names, ",") {
		t.Fatalf("fixture directories %v != embedded contracts %v (run make contracts-sync)", dirs, names)
	}
}

func TestFixturesHashMatchesJCSSHA256OrIsRefused(t *testing.T) {
	for _, path := range fixtureFiles(t, "hash/*.json") {
		t.Run(filepath.Base(path), func(t *testing.T) {
			var fixture struct {
				Payload json.RawMessage `json:"payload"`
				SHA256  string          `json:"sha256"`
				Expect  string          `json:"expect"`
			}
			if err := json.Unmarshal(readFile(t, path), &fixture); err != nil {
				t.Fatal(err)
			}
			got, err := CanonicalSHA256(fixture.Payload)
			if fixture.Expect == "reject" {
				if !errors.Is(err, ErrNotCanonical) {
					t.Fatalf("want ErrNotCanonical, got %q, %v", got, err)
				}
				return
			}
			if err != nil || got != fixture.SHA256 {
				t.Fatalf("sha256 = %s, %v; want %s", got, err, fixture.SHA256)
			}
		})
	}
}

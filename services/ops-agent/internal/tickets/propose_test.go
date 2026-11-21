package tickets

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"text/template"
	"unicode/utf8"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

var fixtures = filepath.Join("..", "..", "..", "..", "contracts", "fixtures")

func defaultPolicy(t *testing.T) Policy {
	t.Helper()
	p, err := DefaultPolicy()
	if err != nil {
		t.Fatalf("DefaultPolicy: %v", err)
	}
	return p
}

func validator(t *testing.T) *contracts.Validator {
	t.Helper()
	v, err := contracts.New()
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func input(t *testing.T, name string) contracts.ProposeTicketInput {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(fixtures, "propose-ticket-input.v1", "valid", name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	in, err := contracts.Decode[contracts.ProposeTicketInput](validator(t), "propose-ticket-input.v1", data)
	if err != nil {
		t.Fatal(err)
	}
	return in
}

// enum reads one enumeration of incident.v1 from the embedded schema copy, so the policy is checked
// against the contract rather than against a list repeated here.
func enum(t *testing.T, def string) []string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "contracts", "schemas", "incident.v1.schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	var schema struct {
		Defs map[string]struct {
			Enum []string `json:"enum"`
		} `json:"$defs"`
	}
	if err := json.Unmarshal(data, &schema); err != nil || len(schema.Defs[def].Enum) == 0 {
		t.Fatalf("no %s enum: %v", def, err)
	}
	return schema.Defs[def].Enum
}

func TestDefaultPolicyHasARuleForEveryContractValue(t *testing.T) {
	p := defaultPolicy(t)
	for _, cause := range enum(t, "cause") {
		if _, ok := p.categories[cause]; !ok {
			t.Errorf("no category for cause %s", cause)
		}
	}
	for _, severity := range enum(t, "severity") {
		if _, ok := p.matrix[severity]; !ok {
			t.Errorf("no priority row for severity %s", severity)
		}
	}
	for _, lang := range []string{"es", "ca", "en"} {
		localized, err := ParsePolicy([]byte(strings.Replace(string(policyJSON), `"language": "es"`, `"language": "`+lang+`"`, 1)))
		if err != nil {
			t.Fatalf("%s: %v", lang, err)
		}
		for _, effect := range enum(t, "effect") {
			if localized.text.Effects[effect] == "" {
				t.Errorf("%s: no label for effect %s", lang, effect)
			}
		}
	}
}

func TestProposeR2NFixture(t *testing.T) {
	got, err := defaultPolicy(t).Propose(input(t, "r2n-signalling-fault"))
	if err != nil {
		t.Fatal(err)
	}
	want := contracts.TicketProposal{
		ProposalID: "tkp-r2n-ticket", IncidentID: "rp-20261120-0742-r2n", ActionID: "act-r2n-ticket",
		// sha256 of {"category":"infrastructure","incident_id":"rp-20261120-0742-r2n"}, computed with Python.
		DedupeKey: "00bfe119c45c7b70b4a71112c551bc150b75e04d5bb554d439164a5485437101",
		Category:  "infrastructure", Priority: "P2",
		Title:         "Infraestructura en R2N: retrasos importantes",
		AffectedLines: []string{"R2N"},
	}
	description := got.Description
	got.Description = ""
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("proposal =\n%+v\nwant\n%+v", got, want)
	}
	for _, part := range []string{
		"Incidencia rp-20261120-0742-r2n detectada el 20/11/2026 07:42 (hora de Madrid), en hora punta.",
		"Retraso estimado: 20 min.",
		"Causa probable: El estado de línea notifica un fallo del enclavamiento",
		"Resumen del diagnóstico (generado por IA; revisar antes de actuar): Avería de señalización",
	} {
		if !strings.Contains(description, part) {
			t.Errorf("description lacks %q:\n%s", part, description)
		}
	}
}

func TestProposeIsDeterministicAndAlwaysMeetsTheContract(t *testing.T) {
	p, v := defaultPolicy(t), validator(t)
	for _, name := range []string{"r2n-signalling-fault", "r4-strike-no-budget", "storm-at-bounds"} {
		t.Run(name, func(t *testing.T) {
			first, err := p.Propose(input(t, name))
			if err != nil {
				t.Fatal(err)
			}
			again, _ := p.Propose(input(t, name))
			if !reflect.DeepEqual(first, again) {
				t.Fatal("two proposals from the same input differ")
			}
			doc, _ := json.Marshal(first)
			if err := v.Validate("ticket-proposal.v1", doc); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestPriorityMatrix(t *testing.T) {
	p := defaultPolicy(t)
	// 2026-11-20 is a Friday and 2026-11-21 a Saturday; Madrid is UTC+1 in November.
	cases := []struct {
		name, severity, detectedAt string
		lines                      []string
		want                       string
	}{
		{"warning one line at peak", "WARNING", "2026-11-20T07:42:00+01:00", []string{"R2N"}, "P2"},
		{"warning one line off peak", "WARNING", "2026-11-20T10:00:00+01:00", []string{"R2N"}, "P3"},
		{"saturday is never peak", "WARNING", "2026-11-21T08:00:00+01:00", []string{"R2N"}, "P3"},
		{"utc input is read in madrid time", "WARNING", "2026-11-20T06:42:00Z", []string{"R2N"}, "P2"},
		{"severe one line off peak", "SEVERE", "2026-11-20T12:00:00+01:00", []string{"R1"}, "P2"},
		{"severe one line at peak", "SEVERE", "2026-11-20T18:00:00+01:00", []string{"R1"}, "P1"},
		{"severe three lines off peak", "SEVERE", "2026-11-20T23:00:00+01:00", []string{"R1", "R2", "R3"}, "P1"},
		{"warning three lines off peak", "WARNING", "2026-11-20T23:00:00+01:00", []string{"R1", "R2", "R3"}, "P2"},
		{"warning two lines is one-line scope", "WARNING", "2026-11-20T23:00:00+01:00", []string{"R1", "R2"}, "P3"},
		{"info one line at peak", "INFO", "2026-11-20T08:00:00+01:00", []string{"R1"}, "P4"},
		{"info many lines at peak", "INFO", "2026-11-20T08:00:00+01:00", []string{"R1", "R2", "R3"}, "P3"},
		{"unknown severity one line", "UNKNOWN_SEVERITY", "2026-11-20T08:00:00+01:00", []string{"R1"}, "P3"},
		{"unknown severity many lines", "UNKNOWN_SEVERITY", "2026-11-20T08:00:00+01:00", []string{"R1", "R2", "R3"}, "P2"},
		{"window start is peak", "WARNING", "2026-11-20T06:30:00+01:00", []string{"R1"}, "P2"},
		{"window end is not peak", "WARNING", "2026-11-20T09:30:00+01:00", []string{"R1"}, "P3"},
		{"last second of the evening window", "WARNING", "2026-11-20T19:59:59+01:00", []string{"R1"}, "P2"},
		{"evening window end", "WARNING", "2026-11-20T20:00:00+01:00", []string{"R1"}, "P3"},
		// 2026-03-29 starts summer time: 04:45Z is 05:45 on Friday 27 but 06:45 on Monday 30.
		{"winter time before the dst change", "WARNING", "2026-03-27T04:45:00Z", []string{"R1"}, "P3"},
		{"summer time after the dst change", "WARNING", "2026-03-30T04:45:00Z", []string{"R1"}, "P2"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			in := input(t, "r2n-signalling-fault")
			in.Incident.Severity, in.Incident.DetectedAt, in.Incident.Lines = c.severity, c.detectedAt, c.lines
			in.Diagnosis.AffectedLines = c.lines
			got, err := p.Propose(in)
			if err != nil || got.Priority != c.want {
				t.Fatalf("priority = %q, %v; want %q", got.Priority, err, c.want)
			}
		})
	}
}

func TestCategoryFollowsTheDiagnosedCauseAndKeysTheDedupe(t *testing.T) {
	p := defaultPolicy(t)
	keys := map[string]string{}
	for cause, want := range map[string]string{
		"TECHNICAL_PROBLEM": "infrastructure", "MAINTENANCE": "infrastructure", "WEATHER": "weather",
		"STRIKE": "staff", "ACCIDENT": "third_party", "POLICE_ACTIVITY": "third_party", "HOLIDAY": "other",
		"UNKNOWN_CAUSE": "other",
	} {
		in := input(t, "r2n-signalling-fault")
		in.Incident.Cause = "OTHER_CAUSE" // the diagnosis decides, not the alert
		in.Diagnosis.ProbableCause = cause
		got, err := p.Propose(in)
		if err != nil || got.Category != want {
			t.Fatalf("%s: category = %q, %v; want %q", cause, got.Category, err, want)
		}
		key, _ := DedupeKey(in.Incident.IncidentID, want)
		if got.DedupeKey != key {
			t.Fatalf("%s: dedupe key does not follow the category", cause)
		}
		keys[want] = key
	}
	if len(keys) != 5 {
		t.Fatalf("five categories must give five dedupe keys, got %d", len(keys))
	}
	other := input(t, "r2n-signalling-fault")
	other.ActionID = "act-r2n-ticket-retry"
	got, _ := p.Propose(other)
	if got.DedupeKey != keys["infrastructure"] || got.ProposalID != "tkp-r2n-ticket-retry" {
		t.Fatalf("another action for the same incident and category must share the dedupe key: %+v", got)
	}
}

func TestAffectedLinesMergeIncidentAndDiagnosisWithinTheContract(t *testing.T) {
	p := defaultPolicy(t)
	in := input(t, "r2n-signalling-fault")
	in.Incident.Lines = []string{"R2N", "R2"}
	in.Diagnosis.AffectedLines = []string{"R2", "R11", "R2N"}
	got, err := p.Propose(in)
	if err != nil || !reflect.DeepEqual(got.AffectedLines, []string{"R2N", "R2", "R11"}) || got.Priority != "P1" {
		t.Fatalf("lines = %v priority = %s, %v", got.AffectedLines, got.Priority, err)
	}

	storm := input(t, "storm-at-bounds")
	storm.Diagnosis.AffectedLines = slices.Concat(storm.Diagnosis.AffectedLines[:10], []string{"X1", "X2"})
	got, err = p.Propose(storm)
	if err != nil || len(got.AffectedLines) != maxLines || slices.Contains(got.AffectedLines, "X1") {
		t.Fatalf("lines = %v, %v", got.AffectedLines, err)
	}
}

func TestLongTextIsCutToTheContractLimits(t *testing.T) {
	got, err := defaultPolicy(t).Propose(input(t, "storm-at-bounds"))
	if err != nil {
		t.Fatal(err)
	}
	if n := utf8.RuneCountInString(got.Title); n != maxTitle || !strings.HasSuffix(got.Title, "…") {
		t.Fatalf("title has %d code points: %q", n, got.Title)
	}
	if n := utf8.RuneCountInString(got.Description); n > maxDescription || n < 1000 {
		t.Fatalf("description has %d code points", n)
	}

	in := input(t, "storm-at-bounds")
	in.Diagnosis.Summary = strings.Repeat("ñ", 600)
	in.Diagnosis.CauseDetail = strings.Repeat("ç", 400)
	p := defaultPolicy(t)
	p.description = mustTemplate(t, "{{.Summary}}{{.Summary}}{{.Summary}}{{.Summary}}")
	got, err = p.Propose(in)
	if err != nil || utf8.RuneCountInString(got.Description) != maxDescription || !strings.HasSuffix(got.Description, "ñ…") {
		t.Fatalf("description = %d code points, %v", utf8.RuneCountInString(got.Description), err)
	}
}

func TestOtherLanguagesUseTheirTemplates(t *testing.T) {
	for lang, want := range map[string]string{
		"ca": "Infraestructura a R2N: retards importants",
		"en": "Infrastructure on R2N: significant delays",
	} {
		p, err := ParsePolicy([]byte(strings.Replace(string(policyJSON), `"language": "es"`, `"language": "`+lang+`"`, 1)))
		if err != nil {
			t.Fatal(err)
		}
		got, err := p.Propose(input(t, "r2n-signalling-fault"))
		if err != nil || got.Title != want {
			t.Fatalf("%s title = %q, %v", lang, got.Title, err)
		}
	}
}

func mustTemplate(t *testing.T, text string) *template.Template {
	t.Helper()
	tmpl, err := newTemplate("test", text)
	if err != nil {
		t.Fatal(err)
	}
	return tmpl
}

func TestProposeFailsClosed(t *testing.T) {
	cases := map[string]func(*Policy, *contracts.ProposeTicketInput){
		"diagnosis_incident_mismatch": func(_ *Policy, in *contracts.ProposeTicketInput) { in.Diagnosis.IncidentID = "other" },
		"policy_has_no_category":      func(p *Policy, _ *contracts.ProposeTicketInput) { p.categories = map[string]string{} },
		"policy_has_no_priority":      func(p *Policy, _ *contracts.ProposeTicketInput) { p.matrix = map[string]severityRow{} },
		"policy_has_no_effect_label":  func(p *Policy, _ *contracts.ProposeTicketInput) { p.text.Effects = nil },
		"detected_at_unreadable":      func(_ *Policy, in *contracts.ProposeTicketInput) { in.Incident.DetectedAt = "yesterday" },
		"policy_template_failed": func(p *Policy, _ *contracts.ProposeTicketInput) {
			p.title = mustTemplate(t, "{{.Missing}}")
		},
		"policy_template_failed ": func(p *Policy, _ *contracts.ProposeTicketInput) {
			p.description = mustTemplate(t, "{{.Missing}}")
		},
	}
	for want, breakIt := range cases {
		t.Run(want, func(t *testing.T) {
			p, in := defaultPolicy(t), input(t, "r2n-signalling-fault")
			breakIt(&p, &in)
			if _, err := p.Propose(in); err == nil || err.Error() != strings.TrimSpace(want) {
				t.Fatalf("err = %v, want %s", err, want)
			}
		})
	}
}

func TestParsePolicyRejectsBrokenFiles(t *testing.T) {
	replace := func(old, new string) []byte {
		if !strings.Contains(string(policyJSON), old) {
			t.Fatalf("policy.json no longer contains %q", old)
		}
		return []byte(strings.Replace(string(policyJSON), old, new, 1))
	}
	for name, data := range map[string][]byte{
		"not json":           []byte("{"),
		"unknown field":      replace(`"language": "es",`, `"language": "es", "auto_approve": true,`),
		"unknown timezone":   replace(`"Europe/Madrid"`, `"Europe/Atlantis"`),
		"empty timezone":     replace(`"Europe/Madrid"`, `""`),
		"weekday zero":       replace(`[1, 2, 3, 4, 5]`, `[0]`),
		"weekday eight":      replace(`[1, 2, 3, 4, 5]`, `[8]`),
		"bad window time":    replace(`"06:30"`, `"6h30"`),
		"empty window":       replace(`"from": "06:30", "to": "09:30"`, `"from": "09:30", "to": "09:30"`),
		"one line is many":   replace(`"many_lines_from": 3`, `"many_lines_from": 1`),
		"unknown category":   replace(`"WEATHER": "weather"`, `"WEATHER": "act_of_god"`),
		"unknown priority":   replace(`"off_peak": "P2", "peak": "P1"`, `"off_peak": "P0", "peak": "P1"`),
		"no such language":   replace(`"language": "es"`, `"language": "fr"`),
		"missing label":      replace(`"staff": "Personal",`+"\n        "+`"other": "Otros"`, `"other": "Otros"`),
		"broken title":       replace(`"title": "{{.Category}} en`, `"title": "{{.Category en`),
		"broken description": replace(`"description": "Incidencia`, `"description": "{{if}}Incidencia`),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := ParsePolicy(data); err == nil {
				t.Fatal("want an error")
			}
		})
	}
}

func TestCheckDedupeKeyRecomputesTheKey(t *testing.T) {
	got, err := defaultPolicy(t).Propose(input(t, "r2n-signalling-fault"))
	if err != nil || CheckDedupeKey(got) != nil {
		t.Fatalf("a proposal from the rules must pass: %v", err)
	}
	for name, edit := range map[string]func(*contracts.TicketProposal){
		"key of another incident": func(p *contracts.TicketProposal) { p.DedupeKey, _ = DedupeKey("rp-other", p.Category) },
		"key of another category": func(p *contracts.TicketProposal) { p.Category = "weather" },
		"a fresh key per call":    func(p *contracts.TicketProposal) { p.DedupeKey = strings.Repeat("e", 64) },
	} {
		t.Run(name, func(t *testing.T) {
			p := got
			edit(&p)
			if err := CheckDedupeKey(p); err != ErrDedupeKeyMismatch {
				t.Fatalf("err = %v", err)
			}
		})
	}
}

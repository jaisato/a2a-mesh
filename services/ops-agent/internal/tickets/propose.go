// Package tickets holds the ops agent's deterministic ticket rules: how a diagnosed incident
// becomes a ticket-proposal.v1 (category, priority, text and dedupe key) and the TicketPort that
// opens an approved proposal exactly once.
package tickets

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"text/template"
	"time"
	_ "time/tzdata" // the runtime image has no zoneinfo; Europe/Madrid must resolve anyway

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

//go:embed policy.json
var policyJSON []byte

// Schema limits of ticket-proposal.v1, in code points as JSON Schema counts them.
const (
	maxTitle       = 120
	maxDescription = 2000
	maxLines       = 20
)

var (
	priorities = []string{"P1", "P2", "P3", "P4"}
	categories = []string{"infrastructure", "rolling_stock", "weather", "third_party", "staff", "other"}
)

// Policy is the parsed rule file (policy.json): cause → category table, priority matrix and the
// text templates of the configured language.
type Policy struct {
	categories  map[string]string
	location    *time.Location
	peakDays    []time.Weekday
	peakWindows [][2]time.Duration
	manyLines   int
	matrix      map[string]severityRow
	text        language
	title       *template.Template
	description *template.Template
}

type policyFile struct {
	Language   string            `json:"language"`
	Categories map[string]string `json:"categories"`
	Priority   struct {
		Timezone    string `json:"timezone"`
		PeakDays    []int  `json:"peak_days"`
		PeakWindows []struct {
			From string `json:"from"`
			To   string `json:"to"`
		} `json:"peak_windows"`
		ManyLinesFrom int                    `json:"many_lines_from"`
		Matrix        map[string]severityRow `json:"matrix"`
	} `json:"priority"`
	Templates map[string]language `json:"templates"`
}

type severityRow struct {
	OneLine   peakCell `json:"one_line"`
	ManyLines peakCell `json:"many_lines"`
}

type peakCell struct {
	OffPeak string `json:"off_peak"`
	Peak    string `json:"peak"`
}

type language struct {
	TimeLayout  string            `json:"time_layout"`
	Title       string            `json:"title"`
	Description string            `json:"description"`
	Categories  map[string]string `json:"categories"`
	Effects     map[string]string `json:"effects"`
}

// DefaultPolicy parses the embedded policy.json.
func DefaultPolicy() (Policy, error) { return ParsePolicy(policyJSON) }

// ParsePolicy parses and checks a rule file: unknown fields, a category or priority outside the
// contract, a bad timezone, window or template all fail. Rules for a cause, severity or effect the
// file does not list fail at proposal time, closed (the default file covers every enum value).
func ParsePolicy(data []byte) (Policy, error) {
	var file policyFile
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		return Policy{}, fmt.Errorf("ticket policy: %w", err)
	}
	p := Policy{categories: file.Categories, manyLines: file.Priority.ManyLinesFrom,
		matrix: file.Priority.Matrix}
	var err error
	if p.location, err = time.LoadLocation(file.Priority.Timezone); err != nil || file.Priority.Timezone == "" {
		return Policy{}, fmt.Errorf("ticket policy: timezone %q: %v", file.Priority.Timezone, err)
	}
	for _, day := range file.Priority.PeakDays {
		if day < 1 || day > 7 {
			return Policy{}, fmt.Errorf("ticket policy: peak day %d is not an ISO weekday (1-7)", day)
		}
		p.peakDays = append(p.peakDays, time.Weekday(day%7))
	}
	for _, window := range file.Priority.PeakWindows {
		from, errFrom := clock(window.From)
		to, errTo := clock(window.To)
		if errFrom != nil || errTo != nil || from >= to {
			return Policy{}, fmt.Errorf("ticket policy: peak window %s-%s", window.From, window.To)
		}
		p.peakWindows = append(p.peakWindows, [2]time.Duration{from, to})
	}
	if p.manyLines < 2 {
		return Policy{}, errors.New("ticket policy: many_lines_from must be at least 2")
	}
	for cause, category := range p.categories {
		if !slices.Contains(categories, category) {
			return Policy{}, fmt.Errorf("ticket policy: cause %s maps to unknown category %q", cause, category)
		}
	}
	for severity, row := range p.matrix {
		for _, priority := range []string{row.OneLine.OffPeak, row.OneLine.Peak, row.ManyLines.OffPeak, row.ManyLines.Peak} {
			if !slices.Contains(priorities, priority) {
				return Policy{}, fmt.Errorf("ticket policy: severity %s has priority %q", severity, priority)
			}
		}
	}
	text, ok := file.Templates[file.Language]
	if !ok || text.TimeLayout == "" {
		return Policy{}, fmt.Errorf("ticket policy: no templates for language %q", file.Language)
	}
	for _, category := range categories {
		if text.Categories[category] == "" {
			return Policy{}, fmt.Errorf("ticket policy: language %s has no label for %s", file.Language, category)
		}
	}
	p.text = text
	if p.title, err = newTemplate("title", text.Title); err != nil {
		return Policy{}, fmt.Errorf("ticket policy: %w", err)
	}
	if p.description, err = newTemplate("description", text.Description); err != nil {
		return Policy{}, fmt.Errorf("ticket policy: %w", err)
	}
	return p, nil
}

func newTemplate(name, text string) (*template.Template, error) {
	return template.New(name).Option("missingkey=error").Parse(text)
}

func clock(value string) (time.Duration, error) {
	t, err := time.Parse("15:04", value)
	if err != nil {
		return 0, err
	}
	return time.Duration(t.Hour())*time.Hour + time.Duration(t.Minute())*time.Minute, nil
}

// textData is what the title and description templates see. CauseDetail and Summary are LLM output
// over untrusted alert text: they are copied as data, bounded by the field limits.
type textData struct {
	IncidentID, Category, Effect, Lines, DetectedAt, CauseDetail, Summary string
	DelayMinutes                                                          int
	Peak                                                                  bool
}

// Propose turns a validated propose-ticket-input.v1 into a ticket-proposal.v1. It is a pure
// function of the policy and the input: the same input always yields the same proposal.
func (p Policy) Propose(in contracts.ProposeTicketInput) (contracts.TicketProposal, error) {
	incident, diagnosis := in.Incident, in.Diagnosis
	if diagnosis.IncidentID != incident.IncidentID {
		return contracts.TicketProposal{}, errors.New("diagnosis_incident_mismatch")
	}
	category, ok := p.categories[diagnosis.ProbableCause]
	if !ok {
		return contracts.TicketProposal{}, errors.New("policy_has_no_category")
	}
	detected, err := time.Parse(time.RFC3339Nano, incident.DetectedAt)
	if err != nil {
		return contracts.TicketProposal{}, errors.New("detected_at_unreadable")
	}
	lines := affectedLines(incident.Lines, diagnosis.AffectedLines)
	local := detected.In(p.location)
	peak := p.isPeak(local)
	priority, ok := p.priority(incident.Severity, len(lines) >= p.manyLines, peak)
	if !ok {
		return contracts.TicketProposal{}, errors.New("policy_has_no_priority")
	}
	effect, ok := p.text.Effects[incident.Effect]
	if !ok {
		return contracts.TicketProposal{}, errors.New("policy_has_no_effect_label")
	}
	data := textData{
		IncidentID: incident.IncidentID, Category: p.text.Categories[category], Effect: effect,
		Lines: strings.Join(lines, ", "), DetectedAt: local.Format(p.text.TimeLayout),
		CauseDetail: diagnosis.CauseDetail, Summary: diagnosis.Summary,
		DelayMinutes: diagnosis.Impact.EstimatedDelayMinutes, Peak: peak,
	}
	title, err := render(p.title, data, maxTitle)
	if err != nil {
		return contracts.TicketProposal{}, err
	}
	description, err := render(p.description, data, maxDescription)
	if err != nil {
		return contracts.TicketProposal{}, err
	}
	dedupe, err := DedupeKey(incident.IncidentID, category)
	if err != nil {
		return contracts.TicketProposal{}, err
	}
	return contracts.TicketProposal{
		ProposalID:    "tkp-" + strings.TrimPrefix(in.ActionID, "act-"),
		IncidentID:    incident.IncidentID,
		ActionID:      in.ActionID,
		DedupeKey:     dedupe,
		Category:      category,
		Priority:      priority,
		Title:         title,
		Description:   description,
		AffectedLines: lines,
	}, nil
}

// DedupeKey is the lowercase hex SHA-256 of the JCS form of {incident_id, category}: one ticket per
// incident and category, whichever action proposes it.
func DedupeKey(incidentID, category string) (string, error) {
	doc, err := json.Marshal(map[string]string{"incident_id": incidentID, "category": category})
	if err != nil {
		return "", err
	}
	return contracts.CanonicalSHA256(doc)
}

// ErrDedupeKeyMismatch: a proposal whose dedupe_key is not DedupeKey(incident_id, category), so it
// could open one ticket per call or squat another incident's key.
var ErrDedupeKeyMismatch = errors.New("proposal_dedupe_key_mismatch")

// CheckDedupeKey recomputes the proposal's dedupe key: it is never trusted as sent.
func CheckDedupeKey(p contracts.TicketProposal) error {
	key, err := DedupeKey(p.IncidentID, p.Category)
	if err != nil || key != p.DedupeKey {
		return ErrDedupeKeyMismatch
	}
	return nil
}

// affectedLines is the incident's lines followed by the ones only the diagnosis names, in order and
// without repeats, capped at the contract's 20.
func affectedLines(incident, diagnosis []string) []string {
	lines := make([]string, 0, len(incident)+len(diagnosis))
	for _, line := range slices.Concat(incident, diagnosis) {
		if !slices.Contains(lines, line) {
			lines = append(lines, line)
		}
	}
	return lines[:min(len(lines), maxLines)]
}

func (p Policy) isPeak(local time.Time) bool {
	if !slices.Contains(p.peakDays, local.Weekday()) {
		return false
	}
	since := time.Duration(local.Hour())*time.Hour + time.Duration(local.Minute())*time.Minute +
		time.Duration(local.Second())*time.Second
	for _, window := range p.peakWindows {
		if since >= window[0] && since < window[1] {
			return true
		}
	}
	return false
}

func (p Policy) priority(severity string, manyLines, peak bool) (string, bool) {
	row, ok := p.matrix[severity]
	if !ok {
		return "", false
	}
	cell := row.OneLine
	if manyLines {
		cell = row.ManyLines
	}
	if peak {
		return cell.Peak, true
	}
	return cell.OffPeak, true
}

func render(t *template.Template, data textData, limit int) (string, error) {
	var out strings.Builder
	if err := t.Execute(&out, data); err != nil {
		return "", errors.New("policy_template_failed")
	}
	text := []rune(strings.TrimSpace(out.String()))
	if len(text) > limit {
		text = append(text[:limit-1], '…')
	}
	return string(text), nil
}

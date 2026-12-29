package main

import (
	"strings"
	"testing"

	"charm.land/lipgloss/v2"
)

func pickerProviders() []providerInfo {
	ps := []providerInfo{
		{ID: "ollama", Name: "Ollama (local)", Kind: "ollama", URL: "http://localhost:11434", Local: true, Detected: true, Reachable: true, DetectedReason: "local server running"},
		{ID: "openai", Name: "OpenAI", Kind: "openai", URL: "https://api.openai.com/v1", Link: "https://platform.openai.com/api-keys", KeyEnv: "OPENAI_API_KEY", RequiresKey: true, Detected: true, KeySet: true, DetectedReason: "key set: OPENAI_API_KEY", Hint: "GPT models"},
	}
	for i := 0; i < 36; i++ {
		ps = append(ps, providerInfo{
			ID:          "provider-" + string(rune('a'+i%26)) + string(rune('0'+i/26)),
			Name:        "Provider " + string(rune('A'+i%26)) + " (extra)",
			Kind:        "openai",
			URL:         "https://example.com/v1",
			KeyEnv:      "PROVIDER_API_KEY",
			RequiresKey: true,
		})
	}
	return ps
}

func testModel(w, h int) model {
	m := newModel(&Client{}, false)
	m.width, m.height = w, h
	m.viewport.SetWidth(w - 4)
	m.viewport.SetHeight(max(h-16, 5))
	m.input.SetWidth(w - 6)
	return m
}

func TestProviderPickerFitsScreen(t *testing.T) {
	m := testModel(100, 28)
	m.status.Provider = "ollama"
	cmd := m.openProviderPicker(pickerProviders())
	if cmd == nil {
		t.Fatalf("expected init cmd")
	}
	if m.form == nil || m.formKind != formProvider {
		t.Fatalf("picker did not open: form=%v kind=%v", m.form, m.formKind)
	}
	view := m.View()
	if lipgloss.Height(view.Content) > m.height {
		t.Fatalf("view height %d exceeds terminal height %d", lipgloss.Height(view.Content), m.height)
	}
	for _, want := range []string{"Select provider", "Ollama (local)", "Detected: Ollama (local), OpenAI"} {
		if !strings.Contains(view.Content, want) {
			t.Fatalf("picker view missing %q:\n%s", want, view.Content)
		}
	}
}

func TestProviderPickerSmallTerminalFits(t *testing.T) {
	m := testModel(80, 16)
	m.status.Provider = "ollama"
	m.openProviderPicker(pickerProviders())
	view := m.View()
	if lipgloss.Height(view.Content) > m.height {
		t.Fatalf("small view height %d exceeds terminal height %d", lipgloss.Height(view.Content), m.height)
	}
	if !strings.Contains(view.Content, "Select provider") {
		t.Fatalf("missing title:\n%s", view.Content)
	}
}

func TestProviderSelectionAdvancesToLinkForm(t *testing.T) {
	m := testModel(100, 28)
	m.status.Provider = "ollama"
	m.providers = pickerProviders()
	m.openProviderPicker(m.providers)
	if m.formKind != formProvider || m.draft == nil {
		t.Fatalf("picker not open")
	}
	// Simulate completing the picker (what Update does when huh form completes).
	m.draft.provider = "openai"
	cmd := m.completeForm(formProvider, m.draft)
	if m.formKind != formProviderLink {
		t.Fatalf("expected provider link form, got kind=%d cmd=%v", m.formKind, cmd)
	}
	if m.draft.provider != "openai" || m.draft.url != "https://api.openai.com/v1" {
		t.Fatalf("wrong draft: %+v", m.draft)
	}
	view := m.View()
	for _, want := range []string{"API link", "OPENAI_API_KEY", "Keys / docs"} {
		if !strings.Contains(view.Content, want) {
			t.Fatalf("link form missing %q:\n%s", want, view.Content)
		}
	}
}

func TestConnectLinkEnterSubmitsConnectInfo(t *testing.T) {
	m := testModel(100, 28)
	m.providers = pickerProviders()
	p, _ := m.findProvider("openai")
	m.openProviderLink(p, &formDraft{}, "")
	if m.formKind != formProviderLink {
		t.Fatalf("expected link form")
	}
	// completeForm for link form should return an RPC command (connect_info).
	cmd := m.completeForm(formProviderLink, m.draft)
	if cmd == nil {
		t.Fatalf("expected command from link form submit")
	}
	// Executing the cmd would call RPC; we just verify it was produced (busy was set).
	if !m.busy {
		t.Fatalf("expected busy while contacting provider")
	}
}

func TestManualModelInputSubmitsConnect(t *testing.T) {
	m := testModel(100, 28)
	d := &formDraft{provider: "openai", providerName: "OpenAI", url: "https://api.openai.com/v1", model: "gpt-4o-mini", apiKey: "k"}
	cmd := m.submitConnect(d)
	if cmd == nil || !m.busy {
		t.Fatalf("expected connect command")
	}
}

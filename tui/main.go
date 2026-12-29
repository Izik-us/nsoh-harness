package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"charm.land/bubbles/v2/spinner"
	"charm.land/bubbles/v2/textarea"
	"charm.land/bubbles/v2/viewport"
	tea "charm.land/bubbletea/v2"
	"charm.land/glamour/v2"
	"charm.land/huh/v2"
	"charm.land/lipgloss/v2"
)

type eventMsg Event
type resultMsg struct {
	method string
	tag    string
	result json.RawMessage
	err    error
	draft  *formDraft
}
type statusMsg struct {
	Model        string `json:"model"`
	Provider     string `json:"provider"`
	ProviderName string `json:"provider_name"`
	URL          string `json:"url"`
	OllamaURL    string `json:"ollama_url"`
	Repo         string `json:"repo"`
	Files        int    `json:"files"`
	Symbols      int    `json:"symbols"`
	Metrics      string `json:"metrics"`
	Permissions  struct {
		Mode  string `json:"mode"`
		Allow int    `json:"allow"`
		Deny  int    `json:"deny"`
	} `json:"permissions"`
	MCP struct {
		Count int  `json:"count"`
		NSoh  bool `json:"nsoh"`
	} `json:"mcp"`
}
type providerInfo struct {
	ID             string `json:"id"`
	Name           string `json:"name"`
	Kind           string `json:"kind"`
	URL            string `json:"url"`
	KeyEnv         string `json:"key_env"`
	KeySet         bool   `json:"key_set"`
	RequiresKey    bool   `json:"requires_key"`
	Link           string `json:"link"`
	Local          bool   `json:"local"`
	Detected       bool   `json:"detected"`
	Reachable      bool   `json:"reachable"`
	DetectedReason string `json:"detected_reason"`
	DefaultModel   string `json:"default_model"`
	Hint           string `json:"hint"`
}
type providersResult struct {
	Providers        []providerInfo `json:"providers"`
	Detected         []string       `json:"detected"`
	InferredProvider string         `json:"inferred_provider"`
}
type mcpServer struct {
	Name      string   `json:"name"`
	Source    string   `json:"source"`
	Scope     string   `json:"scope"`
	Transport string   `json:"transport"`
	Command   string   `json:"command"`
	Args      []string `json:"args"`
	URL       string   `json:"url"`
	Disabled  bool     `json:"disabled"`
	NSoh      bool     `json:"nsoh"`
}
type mcpResult struct {
	Servers []mcpServer `json:"servers"`
	Checked []string    `json:"checked"`
	Errors  []string    `json:"errors"`
}
type modelInfo struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
}
type connectInfo struct {
	Provider     string      `json:"provider"`
	ProviderName string      `json:"provider_name"`
	Kind         string      `json:"kind"`
	Link         string      `json:"link"`
	DefaultModel string      `json:"default_model"`
	URL          string      `json:"url"`
	Model        string      `json:"model"`
	Ready        bool        `json:"ready"`
	Models       []modelInfo `json:"models"`
	Error        string      `json:"error"`
	ModelSource  string      `json:"model_source"`
	KeyEnv       string      `json:"key_env"`
	KeySet       bool        `json:"key_set"`
	HasKey       bool        `json:"has_key"`
	NeedsKey     bool        `json:"needs_key"`
}
type connectResult struct {
	Ok           bool   `json:"ok"`
	Provider     string `json:"provider"`
	ProviderName string `json:"provider_name"`
	URL          string `json:"url"`
	Model        string `json:"model"`
	NumCtx       int    `json:"num_ctx"`
	Load         *struct {
		Ready    bool     `json:"ready"`
		LoadS    float64  `json:"load_s"`
		Warnings []string `json:"warnings"`
		Error    string   `json:"error"`
	} `json:"load"`
}
type metricsData struct {
	Model  string  `json:"model"`
	TPS    float64 `json:"tps"`
	CtxPct float64 `json:"ctx_pct"`
	TTFT   float64 `json:"ttft"`
	Line   string  `json:"line"`
}
type stepData struct {
	N       int    `json:"n"`
	Tool    string `json:"tool"`
	Ok      bool   `json:"ok"`
	Summary string `json:"summary"`
	Output  string `json:"output"`
}
type askResult struct {
	Answer  string `json:"answer"`
	Ok      bool   `json:"ok"`
	Stopped string `json:"stopped"`
	Steps   int    `json:"steps"`
	Patch   string `json:"patch"`
}

type themeSpec struct {
	Label   string
	Accent  string
	Dim     string
	FG      string
	Border  string
	Desc    string
	OK      string
	Err     string
	Agent   string
	Status  string
	Glamour string
	Light   bool
}

var themeOrder = []string{"nsoh", "dracula", "tokyo", "catppuccin", "gruvbox", "nord", "light", "mono"}

var themes = map[string]themeSpec{
	"nsoh":       {"NSOH (default blue)", "81", "250", "255", "244", "249", "42", "203", "86", "252", "dark", false},
	"dracula":    {"Dracula", "141", "245", "255", "240", "249", "84", "203", "117", "252", "dracula", false},
	"tokyo":      {"Tokyo Night", "75", "244", "255", "60", "248", "78", "204", "115", "250", "dark", false},
	"catppuccin": {"Catppuccin Mocha", "183", "245", "255", "238", "249", "121", "211", "117", "252", "dark", false},
	"gruvbox":    {"Gruvbox", "214", "245", "229", "239", "249", "142", "167", "109", "250", "dark", false},
	"nord":       {"Nord", "110", "245", "255", "240", "249", "108", "174", "116", "251", "dark", false},
	"light":      {"Light", "25", "240", "16", "247", "240", "28", "160", "30", "238", "light", true},
	"mono":       {"Monochrome", "255", "245", "255", "240", "249", "255", "196", "255", "250", "dark", false},
}

var (
	activeThemeName = "nsoh"
	glamourStyle    = "dark"
	accent          = lipgloss.Color("81")
	dim             = lipgloss.Color("250")
	fg              = lipgloss.Color("255")
	titleStyle      lipgloss.Style
	boxStyle        lipgloss.Style
	dimStyle        lipgloss.Style
	descStyle       lipgloss.Style
	okStyle         lipgloss.Style
	errStyle        lipgloss.Style
	toolStyle       lipgloss.Style
	userStyle       lipgloss.Style
	agentStyle      lipgloss.Style
	statusStyle     lipgloss.Style
	promptStyle     lipgloss.Style
)

func init() { setTheme("nsoh") }

func normalizeTheme(name string) string {
	n := strings.ToLower(strings.TrimSpace(name))
	n = strings.ReplaceAll(n, "_", "-")
	n = strings.ReplaceAll(n, " ", "-")
	switch n {
	case "default", "blue":
		return "nsoh"
	case "tokyo-night", "tokyonight":
		return "tokyo"
	case "catppuccin-mocha":
		return "catppuccin"
	case "monochrome", "mono":
		return "mono"
	}
	if _, ok := themes[n]; ok {
		return n
	}
	return ""
}

func setTheme(name string) bool {
	key := normalizeTheme(name)
	if key == "" {
		return false
	}
	t := themes[key]
	activeThemeName = key
	accent = lipgloss.Color(t.Accent)
	dim = lipgloss.Color(t.Dim)
	fg = lipgloss.Color(t.FG)
	titleStyle = lipgloss.NewStyle().Bold(true).Foreground(accent)
	boxStyle = lipgloss.NewStyle().Border(lipgloss.RoundedBorder()).BorderForeground(lipgloss.Color(t.Border)).Padding(0, 2)
	dimStyle = lipgloss.NewStyle().Foreground(dim)
	descStyle = lipgloss.NewStyle().Foreground(lipgloss.Color(t.Desc)).Italic(true)
	okStyle = lipgloss.NewStyle().Foreground(lipgloss.Color(t.OK)).Bold(true)
	errStyle = lipgloss.NewStyle().Foreground(lipgloss.Color(t.Err)).Bold(true)
	toolStyle = lipgloss.NewStyle().Foreground(accent).Bold(true)
	userStyle = lipgloss.NewStyle().Foreground(fg).Bold(true)
	agentStyle = lipgloss.NewStyle().Foreground(lipgloss.Color(t.Agent)).Bold(true)
	statusStyle = lipgloss.NewStyle().Foreground(lipgloss.Color(t.Status))
	promptStyle = lipgloss.NewStyle().Foreground(accent).Bold(true)
	glamourStyle = t.Glamour
	return true
}

func currentHuhTheme() huh.ThemeFunc {
	var fn func(bool) *huh.Styles
	switch activeThemeName {
	case "dracula":
		fn = huh.ThemeDracula
	case "catppuccin":
		fn = huh.ThemeCatppuccin
	case "nord", "tokyo":
		fn = huh.ThemeBase16
	case "light":
		fn = huh.ThemeCharm
	default:
		fn = huh.ThemeDracula
	}
	light := themes[activeThemeName].Light
	return huh.ThemeFunc(func(isDark bool) *huh.Styles {
		if light {
			isDark = false
		}
		return fn(isDark)
	})
}

func themeNames() string { return strings.Join(themeOrder, ", ") }

func themeConfigPath() string {
	base, err := os.UserConfigDir()
	if err != nil || base == "" {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return ""
		}
		base = filepath.Join(home, ".config")
	}
	return filepath.Join(base, "nsoh", "tui.json")
}

func loadSavedTheme() string {
	p := themeConfigPath()
	if p == "" {
		return ""
	}
	b, err := os.ReadFile(p)
	if err != nil {
		return ""
	}
	var d struct {
		Theme string `json:"theme"`
	}
	if json.Unmarshal(b, &d) != nil {
		return ""
	}
	return d.Theme
}

func saveTheme(name string) {
	p := themeConfigPath()
	if p == "" {
		return
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		return
	}
	b, err := json.MarshalIndent(map[string]string{"theme": name}, "", "  ")
	if err != nil {
		return
	}
	_ = os.WriteFile(p, append(b, '\n'), 0o644)
}

type formKind int

const (
	formNone formKind = iota
	formApply
	formProvider
	formProviderLink
	formConnectModel
	formModelInput
	formTheme
)

type formDraft struct {
	confirm      bool
	url          string
	model        string
	theme        string
	provider     string
	providerName string
	kind         string
	apiKey       string
	keyEnv       string
	keySet       bool
	needsKey     bool
	link         string
	defaultModel string
	switching    bool
}

const changeURLChoice = "\x00change-url"
const manualModelChoice = "\x00manual-model"

type model struct {
	client      *Client
	viewport    viewport.Model
	input       textarea.Model
	spin        spinner.Model
	status      statusMsg
	providers   []providerInfo
	metrics     string
	ctxLeft     float64
	hasCtx      bool
	lines       []string
	busy        bool
	form        *huh.Form
	formKind    formKind
	draft       *formDraft
	width       int
	height      int
	autoConnect bool
	err         error
}

const welcomeHelp = `To get started, describe a task or try one of these commands:

  /run <goal>  - run the full verified patch pipeline
  /model       - switch the model on the current provider
  /connect     - pick a provider (Ollama, OpenAI, ...), link and model
  /mcp         - list detected MCP servers
  /theme       - change the color theme
  /status      - show current session configuration

  ? for all shortcuts`

const fullHelp = `All commands:

  /run <goal>  - run the full verified patch pipeline
  /model [name] - switch model (picker, or direct by name)
  /connect [provider|url] - pick a provider and connect with its API link
  /mcp         - list detected MCP servers and config sources
  /theme [name] - change the color theme (huh select, saved)
  /status      - show current session configuration
  /patch       - show the sandbox patch
  /apply       - apply verified edits to the workspace
  /undo        - discard sandbox edits
  /help        - show commands
  /quit        - exit

Keys: enter send · pgup/pgdown scroll · ctrl+c quit`

func (m *model) refreshInputTheme() {
	// keep the placeholder visibly different from typed text
	ph := lipgloss.NewStyle().Foreground(lipgloss.Color("242")).Italic(true)
	st := m.input.Styles()
	st.Focused.Placeholder = ph
	st.Blurred.Placeholder = ph
	st.Focused.Prompt = promptStyle
	st.Blurred.Prompt = promptStyle
	st.Focused.Text = lipgloss.NewStyle().Foreground(fg)
	st.Blurred.Text = lipgloss.NewStyle().Foreground(fg)
	m.input.SetStyles(st)
	m.spin.Style = lipgloss.NewStyle().Foreground(accent)
}

func newModel(client *Client, autoConnect bool) model {
	ta := textarea.New()
	ta.Placeholder = "Describe a task"
	ta.Focus()
	ta.Prompt = "› "
	ta.CharLimit = 4000
	ta.SetHeight(1)
	ta.ShowLineNumbers = false
	ta.KeyMap.InsertNewline.SetEnabled(false)
	sp := spinner.New()
	sp.Spinner = spinner.Dot
	vp := viewport.New(viewport.WithWidth(80), viewport.WithHeight(20))
	m := model{client: client, input: ta, spin: sp, viewport: vp, metrics: "", ctxLeft: 100, autoConnect: autoConnect}
	m.refreshInputTheme()
	m.append(welcomeHelp)
	return m
}

func (m model) Init() tea.Cmd {
	cmds := []tea.Cmd{textarea.Blink, m.spin.Tick, waitEvent(m.client), callRPC(m.client, "status", nil)}
	if m.autoConnect {
		cmds = append(cmds, callRPCtag(m.client, "providers", map[string]interface{}{"probe_local": true}, "connect"))
	} else {
		cmds = append(cmds, callRPCtag(m.client, "providers", nil, "cache"))
	}
	return tea.Batch(cmds...)
}

func waitEvent(c *Client) tea.Cmd {
	return func() tea.Msg {
		ev, ok := <-c.Events()
		if !ok {
			return eventMsg(Event{Event: "closed"})
		}
		return eventMsg(ev)
	}
}

func callRPC(c *Client, method string, params interface{}) tea.Cmd {
	return callRPCtag(c, method, params, "")
}

func callRPCtag(c *Client, method string, params interface{}, tag string) tea.Cmd {
	return callRPCctx(c, method, params, tag, nil)
}

func callRPCctx(c *Client, method string, params interface{}, tag string, draft *formDraft) tea.Cmd {
	return func() tea.Msg {
		res, err := c.Call(method, params)
		return resultMsg{method: method, tag: tag, result: res, err: err, draft: draft}
	}
}

func (m model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	var cmds []tea.Cmd
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width, m.height = msg.Width, msg.Height
		// header(1) + panel(10) + gap(1) + input(3) + footer(1)
		fixedH := 1 + 10 + 1 + 3 + 1
		vpH := msg.Height - fixedH
		if vpH < 5 {
			vpH = 5
		}
		m.viewport.SetWidth(msg.Width - 4)
		m.viewport.SetHeight(vpH)
		m.input.SetWidth(msg.Width - 6)
		if m.form != nil {
			if w := m.formWidth(); w > 0 {
				m.form = m.form.WithWidth(w)
			}
			if h := m.formHeight(); h > 0 {
				m.form = m.form.WithHeight(h)
			}
		}
		return m, nil
	case spinner.TickMsg:
		if m.busy {
			var cmd tea.Cmd
			m.spin, cmd = m.spin.Update(msg)
			cmds = append(cmds, cmd)
		}
	case eventMsg:
		ev := Event(msg)
		m.handleEvent(ev)
		if ev.Event != "closed" {
			cmds = append(cmds, waitEvent(m.client))
		}
	case resultMsg:
		m.busy = false
		if cmd := m.handleResult(msg); cmd != nil {
			cmds = append(cmds, cmd)
		}
	case tea.KeyPressMsg:
		if m.form != nil {
			form, cmd := m.form.Update(msg)
			if f, ok := form.(*huh.Form); ok {
				m.form = f
			}
			if m.form.State == huh.StateCompleted {
				kind, draft := m.formKind, m.draft
				m.form, m.formKind, m.draft = nil, formNone, nil
				if next := m.completeForm(kind, draft); next != nil {
					return m, tea.Batch(cmd, next)
				}
				return m, cmd
			}
			if m.form.State == huh.StateAborted {
				m.form, m.formKind, m.draft = nil, formNone, nil
				m.append(dimStyle.Render("cancelled"))
			}
			return m, cmd
		}
		switch msg.String() {
		case "ctrl+c", "esc":
			_ = m.client.Close()
			return m, tea.Quit
		case "?":
			if strings.TrimSpace(m.input.Value()) == "" {
				m.append(fullHelp)
				return m, nil
			}
		case "enter":
			if m.busy {
				return m, nil
			}
			text := strings.TrimSpace(m.input.Value())
			if text == "" {
				return m, nil
			}
			m.input.Reset()
			return m.submit(text)
		case "pgup", "pgdown", "ctrl+u", "ctrl+d":
			var cmd tea.Cmd
			m.viewport, cmd = m.viewport.Update(msg)
			return m, cmd
		}
	}
	if m.form == nil {
		var cmd tea.Cmd
		m.input, cmd = m.input.Update(msg)
		cmds = append(cmds, cmd)
	}
	return m, tea.Batch(cmds...)
}

func (m *model) formWidth() int {
	if m.width <= 0 {
		return 0
	}
	return max(min(m.width-4, 76), 24)
}

// formHeight returns the height budget for a huh form. Chrome around the form is:
// header(1) + blank(1) + panel(10) + blank(1) + footer(1) = 14 lines, and huh
// renders one extra line (blank line before its help footer).
func (m *model) formHeight() int {
	if m.height <= 0 {
		return 0
	}
	h := m.height - 16
	if h < 5 {
		h = 5
	}
	return h
}

func (m *model) openForm(kind formKind, draft *formDraft, form *huh.Form) tea.Cmd {
	form = form.WithTheme(currentHuhTheme())
	if w := m.formWidth(); w > 0 {
		form = form.WithWidth(w)
	}
	if h := m.formHeight(); h > 0 {
		form = form.WithHeight(h)
	}
	m.form, m.formKind, m.draft = form, kind, draft
	return m.form.Init()
}

func (m *model) providerAlias(id string) string {
	switch strings.ToLower(strings.TrimSpace(id)) {
	case "claude":
		return "anthropic"
	case "google":
		return "gemini"
	case "local":
		return "ollama"
	case "openai-compatible":
		return "custom"
	case "lm-studio":
		return "lmstudio"
	case "together-ai":
		return "together"
	case "x-ai", "grok":
		return "xai"
	case "llamacpp", "llama.cpp":
		return "llama-cpp"
	case "oobabooga", "text-generation-webui":
		return "textgen"
	case "hf":
		return "huggingface"
	case "github-models":
		return "github"
	case "qwen", "alibaba":
		return "dashscope"
	case "kimi":
		return "moonshot"
	case "glm":
		return "zhipu"
	case "baidu", "ernie":
		return "qianfan"
	case "fireworks-ai":
		return "fireworks"
	}
	return id
}

func (m *model) findProvider(id string) (providerInfo, bool) {
	id = m.providerAlias(id)
	for _, p := range m.providers {
		if strings.EqualFold(p.ID, id) || strings.EqualFold(p.Name, id) {
			return p, true
		}
	}
	return providerInfo{}, false
}

func copyDraft(d *formDraft) *formDraft {
	if d == nil {
		return &formDraft{}
	}
	c := *d
	return &c
}

func providerFromDraft(d *formDraft) providerInfo {
	if d == nil {
		return providerInfo{}
	}
	return providerInfo{ID: d.provider, Name: d.providerName, Kind: d.kind, URL: d.url,
		RequiresKey: d.needsKey, KeyEnv: d.keyEnv, KeySet: d.keySet, Link: d.link, DefaultModel: d.defaultModel}
}

func (m *model) draftFromInfo(info connectInfo, base *formDraft, switching bool) *formDraft {
	d := copyDraft(base)
	if info.Provider != "" {
		d.provider = info.Provider
	}
	if info.ProviderName != "" {
		d.providerName = info.ProviderName
	}
	if info.Kind != "" {
		d.kind = info.Kind
	}
	if info.URL != "" {
		d.url = info.URL
	}
	if info.KeyEnv != "" {
		d.keyEnv = info.KeyEnv
	}
	if info.KeySet {
		d.keySet = true
	}
	if info.NeedsKey {
		d.needsKey = true
	}
	if info.Link != "" {
		d.link = info.Link
	}
	if info.DefaultModel != "" {
		d.defaultModel = info.DefaultModel
	}
	d.model = info.Model
	d.switching = switching
	if d.providerName == "" {
		d.providerName = d.provider
	}
	return d
}

func (m *model) openProviderPicker(providers []providerInfo) tea.Cmd {
	ordered := append([]providerInfo(nil), providers...)
	sort.SliceStable(ordered, func(i, j int) bool {
		return pickerRank(ordered[i], m.status.Provider) < pickerRank(ordered[j], m.status.Provider)
	})
	d := &formDraft{}
	opts := make([]huh.Option[string], 0, len(ordered))
	selected := ""
	var detected []string
	for _, p := range ordered {
		mark := "  "
		if p.ID == m.status.Provider {
			mark = "● "
		} else if p.Detected {
			mark = "◆ "
		}
		label := mark + p.Name
		if p.KeySet {
			label += "  · key set"
		} else if p.KeyEnv != "" {
			label += "  · $" + p.KeyEnv
		}
		if p.Local {
			if p.Reachable {
				label += "  · running"
			} else {
				label += "  · local"
			}
		}
		if p.Detected {
			detected = append(detected, p.Name)
		}
		opts = append(opts, huh.NewOption(label, p.ID))
	}
	for _, p := range ordered {
		if p.ID == m.status.Provider {
			selected = p.ID
			break
		}
	}
	if selected == "" {
		for _, p := range ordered {
			if p.Detected {
				selected = p.ID
				break
			}
		}
	}
	if selected == "" && len(ordered) > 0 {
		selected = ordered[0].ID
	}
	d.provider = selected
	desc := "Pick a provider, then confirm its API link and connect"
	if len(detected) > 0 {
		if len(detected) > 4 {
			detected = append(detected[:4], "…")
		}
		desc = "Detected: " + strings.Join(detected, ", ")
	}
	form := huh.NewForm(
		huh.NewGroup(
			huh.NewSelect[string]().
				Title("Select provider").
				Description(desc).
				Options(opts...).
				Value(&d.provider),
		),
	)
	return m.openForm(formProvider, d, form)
}

func pickerRank(p providerInfo, current string) int {
	if p.ID == current {
		return 0
	}
	if p.Detected {
		return 1
	}
	if p.Local {
		return 2
	}
	return 3
}

func (m *model) openProviderLink(p providerInfo, base *formDraft, note string) tea.Cmd {
	d := &formDraft{provider: p.ID, providerName: p.Name, kind: p.Kind, url: p.URL,
		keyEnv: p.KeyEnv, keySet: p.KeySet || p.Detected, needsKey: p.RequiresKey, link: p.Link,
		defaultModel: p.DefaultModel}
	if base != nil {
		d.switching = base.switching
		d.apiKey = base.apiKey
		d.model = base.model
		if base.provider == p.ID && base.url != "" {
			d.url = base.url
		} else if p.ID == "custom" && base.url != "" {
			d.url = base.url
		}
	}
	var parts []string
	if note != "" {
		parts = append(parts, note)
	}
	if p.ID == "custom" {
		parts = append(parts, "Custom OpenAI-compatible provider — enter its API link (usually ends with /v1)")
	} else {
		parts = append(parts, p.Name+" — confirm or edit its API link")
	}
	if p.Link != "" {
		parts = append(parts, "Keys / docs: "+p.Link)
	}
	if p.Hint != "" && p.ID != "custom" {
		parts = append(parts, p.Hint)
	}
	if p.KeyEnv != "" {
		if p.KeySet {
			parts = append(parts, fmt.Sprintf("$%s is set — leave the key blank to use it", p.KeyEnv))
		} else if p.RequiresKey {
			parts = append(parts, fmt.Sprintf("Set $%s or paste a key below", p.KeyEnv))
		} else {
			parts = append(parts, fmt.Sprintf("Optional key ($%s) — leave blank if the server needs none", p.KeyEnv))
		}
	}
	if p.Kind == "ollama" {
		parts = append(parts, "Ollama endpoint, e.g. http://localhost:11434")
	}
	desc := strings.Join(parts, "\n")
	urlInput := huh.NewInput().
		Title("API link").
		Description(desc).
		Placeholder("https://...").
		Value(&d.url)
	fields := []huh.Field{urlInput}
	if p.Kind != "ollama" && (p.KeyEnv != "" || p.ID == "custom" || d.apiKey != "") {
		keyTitle := "API key"
		if p.KeyEnv != "" {
			keyTitle = "API key ($" + p.KeyEnv + ")"
		}
		keyPh := "paste key"
		if p.ID == "custom" {
			keyPh = "optional API key"
		}
		if p.KeySet && p.KeyEnv != "" {
			keyPh = "leave blank to use $" + p.KeyEnv
		}
		if d.apiKey != "" {
			keyPh = "keep current key or paste a new one"
		}
		keyInput := huh.NewInput().
			Title(keyTitle).
			Placeholder(keyPh).
			EchoMode(huh.EchoModePassword).
			Value(&d.apiKey)
		fields = append(fields, keyInput)
	}
	form := huh.NewForm(huh.NewGroup(fields...))
	return m.openForm(formProviderLink, d, form)
}

func (m *model) openModelInput(info connectInfo, base *formDraft, title, note string) tea.Cmd {
	d := m.draftFromInfo(info, base, base != nil && base.switching)
	if d.providerName == "" {
		d.providerName = d.provider
	}
	name := d.providerName
	if name == "" {
		name = "provider"
	}
	desc := fmt.Sprintf("%s · %s", name, d.url)
	if note != "" {
		desc = note + "\n" + desc
	}
	ph := d.defaultModel
	if ph == "" {
		ph = "model id"
	}
	form := huh.NewForm(
		huh.NewGroup(
			huh.NewInput().
				Title(title).
				Description(desc).
				Placeholder(ph).
				Value(&d.model),
		),
	)
	return m.openForm(formModelInput, d, form)
}

func (m *model) openConnectModel(info connectInfo, base *formDraft, title string) tea.Cmd {
	d := m.draftFromInfo(info, base, base != nil && base.switching)
	if len(info.Models) == 0 {
		return m.openModelInput(info, d, "Enter model ID", info.Error)
	}
	found := false
	opts := make([]huh.Option[string], 0, len(info.Models)+2)
	for _, mi := range info.Models {
		label := mi.Name
		if mi.Size > 0 {
			label = fmt.Sprintf("%-32s %6.1f GB", mi.Name, float64(mi.Size)/1e9)
		}
		if mi.Name == info.Model || mi.Name == info.Model+":latest" {
			label = "● " + label
			found = true
		} else {
			label = "  " + label
		}
		opts = append(opts, huh.NewOption(label, mi.Name))
	}
	opts = append(opts, huh.NewOption("✎ Enter model manually…", manualModelChoice))
	opts = append(opts, huh.NewOption("↯ Change API link / key…", changeURLChoice))
	if !found || d.model == "" {
		d.model = info.Models[0].Name
	}
	providerName := info.ProviderName
	if providerName == "" {
		providerName = d.providerName
	}
	desc := fmt.Sprintf("%s · %s", providerName, info.URL)
	if info.ModelSource == "known" {
		desc = "live listing failed — showing known models · " + desc
	} else if info.Error != "" {
		desc = info.Error + " · " + desc
	}
	if d.needsKey && !info.HasKey && d.apiKey == "" {
		desc = "key not set · " + desc
	}
	form := huh.NewForm(
		huh.NewGroup(
			huh.NewSelect[string]().
				Title(title).
				Description(desc).
				Options(opts...).
				Value(&d.model),
		),
	)
	return m.openForm(formConnectModel, d, form)
}

func (m *model) openThemePicker() tea.Cmd {
	d := &formDraft{theme: activeThemeName}
	opts := make([]huh.Option[string], 0, len(themeOrder))
	for _, name := range themeOrder {
		t := themes[name]
		label := fmt.Sprintf("%-12s %s", name, t.Label)
		if name == activeThemeName {
			label = "● " + label
		} else {
			label = "  " + label
		}
		opts = append(opts, huh.NewOption(label, name))
	}
	form := huh.NewForm(
		huh.NewGroup(
			huh.NewSelect[string]().
				Title("Select theme").
				Description("Applies immediately and is saved to " + themeConfigPath()).
				Options(opts...).
				Value(&d.theme),
		),
	)
	return m.openForm(formTheme, d, form)
}

func (m *model) submitConnect(d *formDraft) tea.Cmd {
	if d == nil {
		return nil
	}
	model := strings.TrimSpace(d.model)
	if model == "" {
		m.append(dimStyle.Render("cancelled"))
		return nil
	}
	m.busy = true
	tag := ""
	verb := "connecting"
	if d.switching {
		tag = "model"
		verb = "switching"
	}
	where := d.provider
	if where == "" {
		where = "provider"
	}
	m.append(dimStyle.Render(fmt.Sprintf("%s to %s @ %s ...", verb, model, where)))
	return callRPCctx(m.client, "connect", map[string]interface{}{
		"provider": d.provider, "url": d.url, "model": model, "api_key": d.apiKey,
	}, tag, d)
}

func (m *model) completeForm(kind formKind, d *formDraft) tea.Cmd {
	if d == nil {
		return nil
	}
	switch kind {
	case formApply:
		if !d.confirm {
			m.append(dimStyle.Render("cancelled — sandbox edits kept"))
			return nil
		}
		m.busy = true
		m.append(dimStyle.Render("applying patch..."))
		return callRPC(m.client, "apply", nil)
	case formProvider:
		if p, ok := m.findProvider(d.provider); ok {
			return m.openProviderLink(p, &formDraft{switching: d.switching}, "")
		}
		m.append(errStyle.Render("unknown provider: " + d.provider))
		return nil
	case formProviderLink:
		url := strings.TrimSpace(d.url)
		if url == "" {
			m.append(dimStyle.Render("cancelled"))
			return nil
		}
		if !strings.HasPrefix(url, "http://") && !strings.HasPrefix(url, "https://") {
			m.append(errStyle.Render("link must start with http:// or https://"))
			p := providerFromDraft(d)
			nd := copyDraft(d)
			nd.url = url
			return m.openProviderLink(p, nd, "Link must start with http:// or https://")
		}
		d.url = url
		m.busy = true
		tag := "connect"
		verb := "contacting"
		if d.switching {
			tag = "model"
			verb = "checking"
		}
		who := d.providerName
		if who == "" {
			who = d.provider
		}
		m.append(dimStyle.Render(fmt.Sprintf("%s %s (%s) ...", verb, who, url)))
		return callRPCctx(m.client, "connect_info", map[string]interface{}{
			"provider": d.provider, "url": url, "api_key": d.apiKey,
		}, tag, d)
	case formConnectModel:
		if d.model == changeURLChoice {
			p := providerFromDraft(d)
			if p.Name == "" {
				p.Name = d.providerName
			}
			p.URL = d.url
			return m.openProviderLink(p, d, "")
		}
		if d.model == manualModelChoice {
			info := connectInfo{Provider: d.provider, ProviderName: d.providerName, Kind: d.kind, URL: d.url,
				KeyEnv: d.keyEnv, KeySet: d.keySet, NeedsKey: d.needsKey, Link: d.link,
				DefaultModel: d.defaultModel, Model: d.model}
			return m.openModelInput(info, d, "Enter model ID", "")
		}
		return m.submitConnect(d)
	case formModelInput:
		return m.submitConnect(d)
	case formTheme:
		if setTheme(d.theme) {
			m.refreshInputTheme()
			saveTheme(activeThemeName)
			m.append(okStyle.Render("theme set to " + activeThemeName + " — saved"))
		} else {
			m.append(errStyle.Render("unknown theme: " + d.theme))
		}
	}
	return nil
}

func (m *model) echoUser(text string) {
	m.append(promptStyle.Render("› ") + userStyle.Render(text))
}

func (m *model) submit(text string) (tea.Model, tea.Cmd) {
	switch {
	case text == "/quit" || text == "/exit":
		_ = m.client.Close()
		return m, tea.Quit
	case text == "/help":
		m.append(welcomeHelp)
		return m, nil
	case text == "/status":
		m.busy = true
		m.echoUser(text)
		return m, callRPC(m.client, "status", nil)
	case text == "/patch":
		m.busy = true
		m.echoUser(text)
		return m, callRPC(m.client, "patch", nil)
	case text == "/undo":
		m.busy = true
		m.echoUser(text)
		return m, callRPC(m.client, "undo", nil)
	case text == "/apply":
		m.echoUser(text)
		d := &formDraft{}
		form := huh.NewForm(huh.NewGroup(
			huh.NewConfirm().Title("Apply verified edits to workspace?").Value(&d.confirm),
		))
		return m, m.openForm(formApply, d, form)
	case text == "/model" || strings.HasPrefix(text, "/model "):
		arg := strings.TrimSpace(strings.TrimPrefix(text, "/model"))
		m.echoUser(text)
		m.busy = true
		provider := m.status.Provider
		if provider == "" {
			provider = "ollama"
		}
		d := &formDraft{provider: provider, providerName: m.status.ProviderName, url: m.status.URL, switching: true}
		if d.url == "" {
			d.url = m.status.OllamaURL
		}
		if arg == "" {
			return m, callRPCctx(m.client, "connect_info", map[string]interface{}{
				"provider": provider, "url": d.url,
			}, "model", d)
		}
		return m, callRPCctx(m.client, "connect", map[string]interface{}{
			"provider": provider, "url": d.url, "model": arg,
		}, "model", d)
	case text == "/theme" || strings.HasPrefix(text, "/theme "):
		arg := strings.TrimSpace(strings.TrimPrefix(text, "/theme"))
		m.echoUser(text)
		if arg == "" {
			return m, m.openThemePicker()
		}
		if setTheme(arg) {
			m.refreshInputTheme()
			saveTheme(activeThemeName)
			m.append(okStyle.Render("theme set to " + activeThemeName + " — saved"))
		} else {
			m.append(errStyle.Render("unknown theme; available: " + themeNames()))
		}
		return m, nil
	case text == "/mcp":
		m.echoUser(text)
		m.busy = true
		return m, callRPC(m.client, "mcp_servers", nil)
	case text == "/connect" || strings.HasPrefix(text, "/connect "):
		arg := strings.TrimSpace(strings.TrimPrefix(text, "/connect"))
		m.echoUser(text)
		m.busy = true
		switch {
		case arg == "":
			return m, callRPCtag(m.client, "providers", map[string]interface{}{"probe_local": true}, "connect")
		case strings.HasPrefix(arg, "http://"), strings.HasPrefix(arg, "https://"):
			d := &formDraft{url: arg}
			return m, callRPCctx(m.client, "connect_info", map[string]string{"url": arg}, "connect", d)
		default:
			if p, ok := m.findProvider(strings.ToLower(arg)); ok {
				m.busy = false
				return m, m.openProviderLink(p, &formDraft{}, "")
			}
			provider := m.status.Provider
			if provider == "" {
				provider = "ollama"
			}
			d := &formDraft{provider: provider}
			return m, callRPCctx(m.client, "connect", map[string]interface{}{
				"provider": provider, "model": arg,
			}, "", d)
		}
	case strings.HasPrefix(text, "/run "):
		goal := strings.TrimSpace(strings.TrimPrefix(text, "/run "))
		m.busy = true
		m.echoUser(text)
		return m, callRPC(m.client, "run", map[string]string{"goal": goal})
	default:
		m.busy = true
		m.echoUser(text)
		return m, callRPC(m.client, "ask", map[string]string{"task": text})
	}
}

func (m *model) handleEvent(ev Event) {
	switch ev.Event {
	case "metrics":
		var d metricsData
		if json.Unmarshal(ev.Data, &d) == nil {
			m.metrics = d.Line
			if m.metrics == "" {
				m.metrics = fmt.Sprintf("%s  tps=%.1f  ctx=%.0f%%  ttft=%.2fs", d.Model, d.TPS, d.CtxPct, d.TTFT)
			}
			if d.CtxPct > 0 {
				left := 100 - d.CtxPct
				if left < 0 {
					left = 0
				}
				m.ctxLeft, m.hasCtx = left, true
			}
		}
	case "step":
		var d stepData
		if json.Unmarshal(ev.Data, &d) == nil {
			mark := okStyle.Render("✓")
			if !d.Ok {
				mark = errStyle.Render("✗")
			}
			m.append(fmt.Sprintf("%s %s %s", mark, toolStyle.Render(d.Tool), dimStyle.Render(d.Summary)))
		}
	case "log":
		var d struct {
			Msg string `json:"msg"`
		}
		if json.Unmarshal(ev.Data, &d) == nil {
			m.append(dimStyle.Render("log: " + d.Msg))
		}
	case "closed":
		m.append(errStyle.Render("backend disconnected"))
	}
}

func (m *model) md(s string) string {
	if strings.TrimSpace(s) == "" {
		return s
	}
	w := m.width - 6
	if w < 40 {
		w = 80
	}
	r, err := glamour.NewTermRenderer(
		glamour.WithStandardStyle(glamourStyle),
		glamour.WithWordWrap(w),
	)
	if err != nil {
		return s
	}
	out, err := r.Render(s)
	if err != nil {
		return s
	}
	return strings.TrimRight(out, "\n")
}

func (m *model) handleResult(msg resultMsg) tea.Cmd {
	if msg.err != nil {
		m.append(errStyle.Render("error: " + msg.err.Error()))
		if msg.method == "connect" && msg.draft != nil && strings.Contains(strings.ToLower(msg.err.Error()), "api key") {
			p := providerFromDraft(msg.draft)
			if p.ID != "" {
				if p.Name == "" {
					p.Name = p.ID
				}
				return m.openProviderLink(p, msg.draft, msg.err.Error())
			}
		}
		return nil
	}
	switch msg.method {
	case "status":
		var s statusMsg
		if json.Unmarshal(msg.result, &s) == nil {
			m.status = s
			if s.Model == "" && s.Repo == "" {
				m.append(dimStyle.Render("status: backend not ready"))
			} else {
				m.append(dimStyle.Render(fmt.Sprintf("status: %s · %d files · %d symbols", s.Model, s.Files, s.Symbols)))
			}
		}
	case "providers":
		var r providersResult
		if err := json.Unmarshal(msg.result, &r); err != nil || len(r.Providers) == 0 {
			m.append(errStyle.Render("providers: none available"))
			return nil
		}
		m.providers = r.Providers
		if msg.tag == "cache" {
			return nil
		}
		if strings.HasPrefix(msg.tag, "provider:") {
			want := strings.TrimPrefix(msg.tag, "provider:")
			if p, ok := m.findProvider(want); ok {
				return m.openProviderLink(p, &formDraft{}, "")
			}
			m.append(errStyle.Render("unknown provider: " + want))
			return nil
		}
		return m.openProviderPicker(r.Providers)
	case "connect_info":
		var info connectInfo
		if err := json.Unmarshal(msg.result, &info); err != nil {
			m.append(errStyle.Render("connect: bad reply: " + err.Error()))
			return nil
		}
		switching := msg.tag == "model" || (msg.draft != nil && msg.draft.switching)
		base := m.draftFromInfo(info, copyDraft(msg.draft), switching)
		if info.Error != "" {
			lower := strings.ToLower(info.Error)
			keyIssue := strings.Contains(lower, "api key") || strings.Contains(lower, "unauthorized") ||
				strings.Contains(lower, "401") || strings.Contains(lower, "403")
			if keyIssue || (info.Kind == "ollama" && len(info.Models) == 0) {
				m.append(errStyle.Render("connect: " + info.Error))
				p := providerFromDraft(base)
				if p.Name == "" {
					p.Name = info.ProviderName
				}
				if p.Name == "" {
					p.Name = info.Provider
				}
				return m.openProviderLink(p, base, info.Error)
			}
			m.append(dimStyle.Render("connect: " + info.Error))
			if len(info.Models) == 0 {
				return m.openModelInput(info, base, "Enter model ID", info.Error)
			}
		}
		if len(info.Models) == 0 {
			return m.openModelInput(info, base, "Enter model ID", "No models were listed — enter a model ID to continue.")
		}
		m.status.OllamaURL = info.URL
		if info.Provider != "" {
			m.status.Provider = info.Provider
		}
		if info.ProviderName != "" {
			m.status.ProviderName = info.ProviderName
		}
		title := "Select model"
		if switching {
			title = "Switch model"
		}
		return m.openConnectModel(info, base, title)
	case "connect":
		var r connectResult
		if err := json.Unmarshal(msg.result, &r); err != nil || !r.Ok {
			m.append(errStyle.Render("connect failed: " + string(msg.result)))
			return nil
		}
		m.status.Model = r.Model
		m.status.URL = r.URL
		m.status.OllamaURL = r.URL
		if r.Provider != "" {
			m.status.Provider = r.Provider
		}
		if r.ProviderName != "" {
			m.status.ProviderName = r.ProviderName
		}
		label := "connected"
		if msg.tag == "model" {
			label = "model switched"
		}
		where := fmt.Sprintf("%s @ %s", r.Model, r.URL)
		if r.ProviderName != "" {
			where = fmt.Sprintf("%s · %s", r.ProviderName, where)
		}
		m.append(okStyle.Render(fmt.Sprintf("%s: %s", label, where)))
		if r.Load != nil {
			if r.Load.Ready {
				m.append(dimStyle.Render(fmt.Sprintf("model loaded in %.1fs · ctx %d", r.Load.LoadS, r.NumCtx)))
			} else if r.Load.Error != "" {
				m.append(errStyle.Render("load: " + r.Load.Error))
			}
			for _, w := range r.Load.Warnings {
				m.append(dimStyle.Render("warning: " + w))
			}
		}
		return callRPC(m.client, "status", nil)
	case "ask":
		var r askResult
		if json.Unmarshal(msg.result, &r) == nil {
			m.append(agentStyle.Render("nsoh> ") + m.md(r.Answer))
			if r.Patch != "" {
				m.append(dimStyle.Render(fmt.Sprintf("(patch available, %d chars) use /patch or /apply", len(r.Patch))))
			}
		} else {
			m.append(agentStyle.Render("nsoh> ") + string(msg.result))
		}
	case "run":
		var r struct {
			Ok     bool   `json:"ok"`
			Report string `json:"report"`
			Patch  string `json:"patch"`
		}
		if json.Unmarshal(msg.result, &r) == nil {
			status := errStyle.Render("FAILED")
			if r.Ok {
				status = okStyle.Render("VERIFIED")
			}
			m.append(agentStyle.Render("run> ") + status)
			m.append(m.md(r.Report))
		}
	case "patch":
		var r struct {
			Patch string `json:"patch"`
		}
		if json.Unmarshal(msg.result, &r) == nil {
			if strings.TrimSpace(r.Patch) == "" {
				m.append(dimStyle.Render("no patch"))
			} else {
				m.append(r.Patch)
			}
		}
	case "apply":
		var r struct {
			Ok      bool   `json:"ok"`
			Message string `json:"message"`
		}
		if json.Unmarshal(msg.result, &r) == nil {
			if r.Ok {
				m.append(okStyle.Render("applied: " + r.Message))
			} else {
				m.append(errStyle.Render("apply: " + r.Message))
			}
		}
	case "mcp_servers":
		var r mcpResult
		if json.Unmarshal(msg.result, &r) != nil {
			m.append(string(msg.result))
			return nil
		}
		if len(r.Servers) == 0 {
			m.append(dimStyle.Render("no MCP servers detected"))
			if len(r.Checked) > 0 {
				m.append(dimStyle.Render("checked: " + strings.Join(r.Checked, ", ")))
			}
		} else {
			m.append(okStyle.Render(fmt.Sprintf("%d MCP server(s) detected:", len(r.Servers))))
			for _, s := range r.Servers {
				lead := "○"
				name := s.Name
				if s.NSoh {
					lead = "●"
					name = toolStyle.Render(s.Name)
				}
				how := s.Transport
				if s.Command != "" {
					how += ": " + strings.Join(append([]string{s.Command}, s.Args...), " ")
				} else if s.URL != "" {
					how += ": " + s.URL
				}
				flags := ""
				if s.Disabled {
					flags = " [disabled]"
				}
				m.append(fmt.Sprintf("  %s %s  %s/%s  %s%s", lead, name, s.Scope, s.Transport, how, flags))
				m.append(dimStyle.Render("      " + s.Source))
			}
		}
		for _, e := range r.Errors {
			m.append(errStyle.Render("mcp: " + e))
		}
	case "undo":
		m.append(okStyle.Render("sandbox edits discarded"))
	default:
		m.append(string(msg.result))
	}
	return nil
}

func (m *model) append(s string) {
	for _, line := range strings.Split(strings.TrimRight(s, "\n"), "\n") {
		m.lines = append(m.lines, line)
	}
	if len(m.lines) > 2000 {
		m.lines = m.lines[len(m.lines)-2000:]
	}
	m.viewport.SetContent(strings.Join(m.lines, "\n"))
	m.viewport.GotoBottom()
}

func shortPath(p string) string {
	if home, err := os.UserHomeDir(); err == nil && home != "" && strings.HasPrefix(p, home) {
		return "~" + strings.TrimPrefix(p, home)
	}
	return p
}

func (m model) viewPanel() string {
	modelName := m.status.Model
	if modelName == "" {
		modelName = "(connecting...)"
	}
	dir := shortPath(m.status.Repo)
	if dir == "" {
		dir = "~"
	}
	perm := "ask mode"
	if m.status.Permissions.Mode != "" {
		perm = m.status.Permissions.Mode + " mode"
		if m.status.Permissions.Mode == "ask" {
			perm += " · read-only shell auto"
		}
	}
	server := m.status.URL
	if server == "" {
		server = m.status.OllamaURL
	}
	if server == "" {
		server = "(not connected)"
	}
	providerName := m.status.ProviderName
	if providerName == "" {
		providerName = m.status.Provider
	}
	if providerName == "" {
		providerName = "ollama"
	}
	mcp := "none detected"
	if m.status.MCP.Count > 0 {
		mcp = fmt.Sprintf("%d server(s)", m.status.MCP.Count)
		if m.status.MCP.NSoh {
			mcp += " · nsoh configured"
		}
	}
	label := lipgloss.NewStyle().Width(12).Foreground(dim)
	val := lipgloss.NewStyle().Foreground(fg)
	title := lipgloss.NewStyle().Bold(true).Foreground(fg).Render(">_ NSOH")
	rows := []string{
		title,
		"",
		label.Render("provider:") + val.Render(providerName) + dimStyle.Render("   /connect to change"),
		label.Render("model:") + val.Render(modelName) + dimStyle.Render("   /model to switch"),
		label.Render("directory:") + val.Render(dir),
		label.Render("server:") + val.Render(server),
		label.Render("permissions:") + val.Render(perm),
		label.Render("mcp:") + val.Render(mcp) + dimStyle.Render("   /mcp to list"),
	}
	return boxStyle.Render(strings.Join(rows, "\n"))
}

func (m model) View() tea.View {
	header := promptStyle.Render("$ ") + titleStyle.Render("nsoh")
	panel := m.viewPanel()
	body := m.viewport.View()
	input := m.input.View()
	ctx := fmt.Sprintf("%.0f%% context left", m.ctxLeft)
	if !m.hasCtx {
		ctx = "context --"
	}
	if m.busy {
		ctx = m.spin.View() + " " + ctx
	}
	footerLeft := statusStyle.Render(ctx + " · ? for shortcuts")
	footerRight := ""
	if m.metrics != "" && m.metrics != "no metrics yet" {
		footerRight = statusStyle.Render(m.metrics)
	}
	footerGap := m.width - lipgloss.Width(footerLeft) - lipgloss.Width(footerRight) - 2
	if footerGap < 1 {
		footerGap = 1
	}
	footer := footerLeft + strings.Repeat(" ", footerGap) + footerRight
	var content string
	if m.form != nil {
		// The form replaces the scrollback body while active so it always fits
		// inside the terminal instead of being pushed off the bottom edge.
		content = lipgloss.JoinVertical(lipgloss.Left, header, "", panel, "", m.form.View(), footer)
		if m.height > 0 {
			lines := strings.Split(content, "\n")
			if len(lines) > m.height {
				lines = lines[:m.height]
				content = strings.Join(lines, "\n")
			}
		}
	} else {
		content = lipgloss.JoinVertical(lipgloss.Left, header, "", panel, "", body, "", input, footer)
	}
	v := tea.NewView(content)
	v.AltScreen = true
	return v
}

func max(a, b int) int {
	if a > b {
		return a
	}
	return b
}

func main() {
	cmd := flag.String("cmd", "nsoh", "nsoh command")
	theme := flag.String("theme", "", "color theme (see `/theme` list)")
	connectFlag := flag.Bool("connect", false, "open the provider picker on launch")
	flag.Parse()
	autoConnect := *connectFlag
	if rest := flag.Args(); len(rest) > 0 && strings.Trim(strings.ToLower(rest[0]), "/") == "connect" {
		autoConnect = true
	}
	chosen := *theme
	if chosen == "" {
		chosen = os.Getenv("NSOH_THEME")
	}
	if chosen == "" {
		chosen = loadSavedTheme()
	}
	if chosen == "" || !setTheme(chosen) {
		setTheme("nsoh")
	}
	args := []string{"rpc"}
	// allow passing model/config via env in future; keep simple
	client, err := StartClient(*cmd, args...)
	if err != nil {
		fmt.Fprintln(os.Stderr, "start rpc:", err)
		os.Exit(1)
	}
	defer client.Close()
	p := tea.NewProgram(newModel(client, autoConnect))
	if _, err := p.Run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	// graceful shutdown
	_, _ = client.Call("shutdown", nil)
	_ = client.Close()
	time.Sleep(50 * time.Millisecond)
}

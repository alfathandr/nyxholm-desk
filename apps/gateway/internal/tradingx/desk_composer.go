package tradingx

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

// DeskAccount is the account context shown in desk messages.
type DeskAccount struct {
	ID       string `json:"id"`
	Alias    string `json:"alias"`
	Type     string `json:"type"` // label, e.g. "Cent USC"
	Currency string `json:"currency"`
}

// FormatDeskMessage is the deterministic WhatsApp text: the existing per-event formatter plus
// the account line and the WIB timestamp. It does no I/O and finishes well under 1 ms.
func FormatDeskMessage(ev TradeNotificationEvent, fx IDRConverter, acct DeskAccount, at time.Time) string {
	if ev.Currency == "" {
		ev.Currency = acct.Currency
	}
	body := FormatTradeNotificationMessageFX(ev, fx)
	lines := strings.Split(body, "\n")
	head := lines[0]
	rest := lines[1:]
	extra := make([]string, 0, 2)
	if strings.TrimSpace(acct.Alias) != "" || strings.TrimSpace(acct.Type) != "" {
		label := strings.TrimSpace(acct.Alias)
		if label == "" {
			label = acct.ID
		}
		if t := strings.TrimSpace(acct.Type); t != "" {
			label = fmt.Sprintf("%s (%s)", label, t)
		}
		extra = append(extra, fmt.Sprintf("• Akun: *%s*", label))
	}
	extra = append(extra, fmt.Sprintf("• Waktu: %s", FormatTSWib(at)))
	out := append([]string{head}, extra...)
	out = append(out, rest...)
	return strings.Join(out, "\n")
}

// ComposerLLM is the slice of *AIRouter the composer needs.
type ComposerLLM interface {
	Invoke(ctx context.Context, role string, req AIRouterRequest) (AIRouterResult, error)
}

// DefaultComposerTimeout is the hard cap on one composer call.
const DefaultComposerTimeout = 4 * time.Second

// ComposerMaxChars is the maximum length of an LLM-composed message.
const ComposerMaxChars = 700

// MessageComposer rewrites deterministic desk messages with the whatsapp_message_composer role.
type MessageComposer struct {
	LLM     ComposerLLM
	Base    func(ctx context.Context) (AIConfig, error)
	Timeout time.Duration // 0 = DefaultComposerTimeout
}

// ComposeInput carries the facts the composer may use.
type ComposeInput struct {
	Event         DeskEvent
	Account       DeskAccount
	Deterministic string
	NowWib        string
}

// ComposeResult is the text to send and who produced it.
type ComposeResult struct {
	Text     string
	Composer string // "llm:<model>" | "deterministic"
	Err      string // why the deterministic text was kept ("" when the LLM text is used)
}

const composerSystemPrompt = `Kamu menyusun pesan WhatsApp untuk meja trading. Tulis dalam Bahasa Indonesia semi-formal.
Aturan keras:
1. Pakai hanya fakta dari structuredPayload dan deterministicDraft. Jangan menambah angka, harga, lot, waktu, atau penyebab yang tidak ada di sana.
2. Salin setiap angka persis seperti di deterministicDraft, termasuk pemisah ribuan dan desimal.
3. Sebut alias dan tipe akun, simbol, asal aksi persis seperti di draft (nama bot seperti MM Hunter, Hyper Scalper, Trend Runner, AI Autopilot, atau Manual; jangan pernah menulis "python_bot"), nilai uang dalam mata uang akun lalu "≈ Rp ..." bila ada di draft, dan waktu dalam WIB.
4. Maksimal 700 karakter. Satu simbol status di awal, tanpa emoji lain.
5. Kalimat aktif dengan pelaku yang jelas. Tanpa basa-basi pembuka atau penutup. Tanpa tanda pisah panjang (em dash) atau tanda pisah sedang (en dash). Tanpa pola "Bukan X, melainkan Y".
6. Format WhatsApp: *tebal* untuk fakta kunci, satu fakta per baris.
Balas hanya dengan teks pesan.`

var (
	numTokenRe = regexp.MustCompile(`\d+(?:[.,]\d+)*`)
	idLineRe   = regexp.MustCompile("(?m)^• ID: .*$")

	forbiddenPhrases = []string{
		"\u2014", "\u2013", "tentu saja", "perlu dicatat", "perlu diingat", "sebagai ai", "sebagai model", "berikut adalah", "berikut ini",
		"semoga membantu", "jangan ragu", "```", "dalam dunia", "mari kita", "pada dasarnya",
	}
	notXButYRe = regexp.MustCompile(`(?i)\bbukan\b[^.\n]{0,80}\bmelainkan\b`)
)

func numericTokens(s string) map[string]struct{} {
	out := map[string]struct{}{}
	for _, m := range numTokenRe.FindAllString(s, -1) {
		out[m] = struct{}{}
	}
	return out
}

func countEmoji(s string) int {
	n := 0
	for _, r := range s {
		switch {
		case r >= 0x1F000 && r <= 0x1FAFF, r >= 0x2600 && r <= 0x27BF, r >= 0x2B00 && r <= 0x2BFF, r == 0x2705, r == 0x26A0:
			n++
		}
	}
	return n
}

// ValidateComposed checks an LLM rewrite against the deterministic draft. Every number of the draft
// must survive unchanged, no new number may appear (payload and WIB timestamp numbers are allowed),
// and the style rules hold.
func ValidateComposed(deterministic, payloadJSON, tsWib, out string) error {
	out = strings.TrimSpace(out)
	if out == "" {
		return errors.New("empty output")
	}
	if utf8.RuneCountInString(out) > ComposerMaxChars+50 {
		return fmt.Errorf("output too long (%d chars)", utf8.RuneCountInString(out))
	}
	low := strings.ToLower(out)
	for _, p := range forbiddenPhrases {
		if strings.Contains(low, p) {
			return fmt.Errorf("forbidden phrase %q", p)
		}
	}
	if notXButYRe.MatchString(out) {
		return errors.New("forbidden pattern: bukan X melainkan Y")
	}
	if countEmoji(out) > 1 {
		return errors.New("more than one emoji")
	}
	need := numericTokens(idLineRe.ReplaceAllString(deterministic, ""))
	have := numericTokens(out)
	for tok := range need {
		if _, ok := have[tok]; !ok {
			return fmt.Errorf("missing number %q", tok)
		}
	}
	allowed := numericTokens(deterministic + "\n" + payloadJSON + "\n" + tsWib)
	for tok := range have {
		if _, ok := allowed[tok]; !ok {
			return fmt.Errorf("unknown number %q", tok)
		}
	}
	return nil
}

// Compose returns the LLM rewrite when it validates within the timeout, else the deterministic text.
func (c *MessageComposer) Compose(ctx context.Context, in ComposeInput) ComposeResult {
	fallback := func(why string) ComposeResult {
		return ComposeResult{Text: in.Deterministic, Composer: "deterministic", Err: why}
	}
	if c == nil || c.LLM == nil {
		return fallback("composer not configured")
	}
	timeout := c.Timeout
	if timeout <= 0 {
		timeout = DefaultComposerTimeout
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	base := AIConfig{}
	if c.Base != nil {
		b, err := c.Base(cctx)
		if err != nil {
			return fallback("ai config: " + err.Error())
		}
		base = b
	}
	payload := string(in.Event.StructuredPayload)
	user, _ := json.Marshal(map[string]any{
		"event":              in.Event.Event,
		"category":           in.Event.Category,
		"severity":           in.Event.Severity,
		"account":            in.Account,
		"instrument":         in.Event.Instrument,
		"nowWib":             in.NowWib,
		"structuredPayload":  json.RawMessage(rawOrEmpty(in.Event.StructuredPayload)),
		"deterministicDraft": in.Deterministic,
	})
	type outcome struct {
		res AIRouterResult
		err error
	}
	ch := make(chan outcome, 1)
	go func() {
		res, err := c.LLM.Invoke(cctx, RoleWhatsAppMessageComposer, AIRouterRequest{Base: base, SystemPrompt: composerSystemPrompt, UserPayload: string(user)})
		ch <- outcome{res, err}
	}()
	var o outcome
	select {
	case o = <-ch:
	case <-cctx.Done():
		return fallback("composer timeout")
	}
	if o.err != nil {
		if errors.Is(o.err, ErrAllModelsFailed) {
			return fallback("all models failed")
		}
		return fallback("llm error: " + o.err.Error())
	}
	text := strings.TrimSpace(o.res.Content)
	if err := ValidateComposed(in.Deterministic, payload, in.Event.TSWib, text); err != nil {
		return fallback("validation: " + err.Error())
	}
	model := o.res.ModelName
	if model == "" {
		model = o.res.Model
	}
	return ComposeResult{Text: text, Composer: "llm:" + model}
}

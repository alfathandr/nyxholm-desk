package server

import (
	"encoding/json"
	"testing"
)

func TestExtractHermesActions(t *testing.T) {
	single := "Baik, saya atur sekarang.\n```hermes-action\n{\"action\":\"start_bot\",\"accountId\":\"acct-1\",\"botId\":\"mm_hunter\"}\n```\nSelesai."
	acts := extractHermesActions(single)
	if len(acts) != 1 || strField(acts[0], "action") != "start_bot" || strField(acts[0], "accountId") != "acct-1" {
		t.Fatalf("single parse mismatch: %+v", acts)
	}

	multi := "```hermes-action\n[{\"action\":\"update_notifications\",\"numbers\":[\"0812\",\"0813\"]},{\"action\":\"run_backtest\",\"botId\":\"mm_hunter\",\"instrument\":\"XAUUSD\"}]\n```"
	acts2 := extractHermesActions(multi)
	if len(acts2) != 2 || strField(acts2[0], "action") != "update_notifications" || strField(acts2[1], "action") != "run_backtest" {
		t.Fatalf("array parse mismatch: %+v", acts2)
	}

	none := "Tidak ada aksi yang dijalankan."
	if got := extractHermesActions(none); len(got) != 0 {
		t.Fatalf("expected 0 actions, got %+v", got)
	}
}

func TestHermesImagesAndUserMessage(t *testing.T) {
	imgs := sanitizeHermesImages([]string{
		"data:image/png;base64,iVBORw0KGgo=",
		"https://evil.example/x.png",
		"javascript:alert(1)",
		"data:image/jpeg;base64,/9j/4AAQ",
		"data:image/webp;base64,UklGR",
		"data:image/gif;base64,R0lGOD",
		"data:image/png;base64,extra",
	})
	if len(imgs) != hermesMaxImages {
		t.Fatalf("expected %d valid capped images, got %d", hermesMaxImages, len(imgs))
	}

	plain := buildHermesUserMessage("halo", nil)
	var plainObj struct {
		Role    string `json:"role"`
		Content string `json:"content"`
	}
	if err := json.Unmarshal(plain, &plainObj); err != nil || plainObj.Role != "user" || plainObj.Content != "halo" {
		t.Fatalf("plain message mismatch: %s %v", plain, err)
	}

	mm := buildHermesUserMessage("analisa chart", imgs[:1])
	var mmObj struct {
		Role    string `json:"role"`
		Content []struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"content"`
	}
	if err := json.Unmarshal(mm, &mmObj); err != nil || len(mmObj.Content) != 2 || mmObj.Content[0].Type != "text" || mmObj.Content[1].Type != "image_url" {
		t.Fatalf("multimodal message mismatch: %s %v", mm, err)
	}
}

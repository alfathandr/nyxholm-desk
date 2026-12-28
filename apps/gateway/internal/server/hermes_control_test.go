package server

import (
	"testing"
)

func TestExtractHermesActions(t *testing.T) {
	single := "Baik, saya atur sekarang.\n```hermes-action\n{\"action\":\"start_bot\",\"accountId\":\"acct-1\",\"botId\":\"mm_hunter\"}\n```\nSelesai."
	acts := extractHermesActions(single)
	if len(acts) != 1 || strField(acts[0], "action") != "start_bot" || strField(acts[0], "accountId") != "acct-1" {
		t.Fatalf("single parse mismatch: %+v", acts)
	}

	multi := "```hermes-action\n[{\"action\":\"update_notifications\",\"numbers\":[\"0812\",\"0813\"]},{\"action\":\"start_replay\",\"botId\":\"trend_runner\",\"days\":14}]\n```"
	acts2 := extractHermesActions(multi)
	if len(acts2) != 2 || strField(acts2[0], "action") != "update_notifications" || strField(acts2[1], "action") != "start_replay" {
		t.Fatalf("array parse mismatch: %+v", acts2)
	}

	none := "Tidak ada aksi yang dijalankan."
	if got := extractHermesActions(none); len(got) != 0 {
		t.Fatalf("expected 0 actions, got %+v", got)
	}
}

package tradingx

import (
	"strings"
	"testing"
)

func TestRedactJSON(t *testing.T) {
	in := `{"a":{"apiKey":"k","api_secret":"s","apiSecret":""},"phone":"+62 812-3456-7890","recipient":"081234567890","number":"123","n":5,
"text":"{\"apiKey\":\"INNER\",\"phone\":\"6281234567890\"} nyx_mcp_ABCDEFGH12345678"}`
	out := string(RedactJSON([]byte(in)))
	for _, bad := range []string{`"k"`, `"s"`, "812-3456", "081234567890", "INNER", "6281234567890", "ABCDEFGH"} {
		if strings.Contains(out, bad) {
			t.Fatalf("leaked %q in %s", bad, out)
		}
	}
	for _, keep := range []string{`"apiSecret":""`, `"number":"123"`, `"n":5`} {
		if !strings.Contains(out, keep) {
			t.Fatalf("lost %q in %s", keep, out)
		}
	}
	clean := `{"price":2650.5,"x":"<ok>"}`
	if string(RedactJSON([]byte(clean))) != clean {
		t.Fatal("clean document must be unchanged")
	}
}

func TestRedactSSELine(t *testing.T) {
	if string(redactSSELine([]byte("event: message\n"))) != "event: message\n" {
		t.Fatal("non-data line changed")
	}
	got := string(redactSSELine([]byte("data: {\"apiKey\":\"zzz\"}\r\n")))
	if strings.Contains(got, "zzz") || !strings.HasPrefix(got, "data: ") || !strings.HasSuffix(got, "\r\n") {
		t.Fatalf("got %q", got)
	}
	if string(redactSSELine([]byte("data: [DONE]\n"))) != "data: [DONE]\n" {
		t.Fatal("non-json data changed")
	}
}

func TestMaskPhonesInText(t *testing.T) {
	cases := map[string]string{
		"Hubungi 081234567890.":                           "Hubungi +62 812-••••-7890.",
		"chat 6281155556666@c.us tidak terdaftar":         "chat +62 811-••••-6666 tidak terdaftar",
		"WA +6289911112222, cadangan 6287733334444":       "WA +62 899-••••-2222, cadangan +62 877-••••-4444",
		"harga 2650.12, epoch 1772690400, id pos-0812345": "harga 2650.12, epoch 1772690400, id pos-0812345",
		"desimal 0812345678.5 tetap":                      "desimal 0812345678.5 tetap",
		"tanpa angka":                                     "tanpa angka",
	}
	for in, want := range cases {
		if got := MaskPhonesInText(in); got != want {
			t.Fatalf("MaskPhonesInText(%q) = %q, want %q", in, got, want)
		}
	}
	out := string(RedactJSON([]byte(`{"reason":"Hubungi 081234567890 sekarang","price":"2650.10"}`)))
	if strings.Contains(out, "081234567890") || !strings.Contains(out, `"price":"2650.10"`) {
		t.Fatalf("RedactJSON free text: %s", out)
	}
}

func TestMaskPhonesSeparatedAndIDKeys(t *testing.T) {
	for _, in := range []string{"hubungi 0812-3456-7890 segera", "wa +62 812 3456 7890 gagal", "nomor 0812 3456 7890."} {
		got := MaskPhonesInText(in)
		for _, leak := range []string{"3456", "812 3456", "0812-3456"} {
			if strings.Contains(got, leak) {
				t.Fatalf("MaskPhonesInText(%q) = %q leaks %q", in, got, leak)
			}
		}
		if got == in {
			t.Fatalf("not masked: %q", in)
		}
	}
	if got := MaskPhonesInText("harga 2650.10 dan 2651.20 lot 0.05"); got != "harga 2650.10 dan 2651.20 lot 0.05" {
		t.Fatalf("price changed: %q", got)
	}
	raw := `{"positionId":"628123456789012","orderId":"081234567890","id":"628123456789012","ticket":"628123456789012","reason":"hubungi 081234567890 atau 0812-3456-7890"}`
	out := string(RedactJSON([]byte(raw)))
	for _, id := range []string{`"positionId":"628123456789012"`, `"orderId":"081234567890"`, `"id":"628123456789012"`, `"ticket":"628123456789012"`} {
		if !strings.Contains(out, id) {
			t.Fatalf("id key altered, want %s in %s", id, out)
		}
	}
	if strings.Contains(out, "hubungi 081234567890") || strings.Contains(out, "3456-7890") {
		t.Fatalf("free text not masked: %s", out)
	}
}

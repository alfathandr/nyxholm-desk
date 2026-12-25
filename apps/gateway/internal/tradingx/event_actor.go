package tradingx

import "strings"

// botDisplayNames maps engine bot ids onto the names shown in WhatsApp messages.
var botDisplayNames = map[string]string{
	"mm_hunter":     "MM Hunter",
	"hyper_scalper": "Hyper Scalper",
	"trend_runner":  "Trend Runner",
	"ai_autopilot":  "AI Autopilot",
	"manual":        "Manual",
}

// BotDisplayName returns the display name of a bot id ("" when unknown).
func BotDisplayName(botID string) string {
	return botDisplayNames[strings.ToLower(strings.TrimSpace(botID))]
}

func isPythonBotSource(src string) bool {
	return strings.EqualFold(strings.TrimSpace(src), "python_bot")
}

// eventBotLabel is the owner label from botName, else from the botId mapping, else "".
func eventBotLabel(ev TradeNotificationEvent) string {
	if name := strings.TrimSpace(ev.BotName); name != "" && !isPythonBotSource(name) {
		return name
	}
	return BotDisplayName(ev.BotID)
}

func originDisplayName(origin string) string {
	switch strings.ToUpper(strings.TrimSpace(origin)) {
	case "PYTHON_BOT":
		return "Bot Python"
	case "AI_AUTOPILOT":
		return "AI Autopilot"
	case "MANUAL":
		return "Manual"
	case "EXTERNAL_MCP":
		return "Agen MCP"
	case "EXTERNAL":
		return "Eksternal"
	}
	return ""
}

// EventOwnerLabel names who owns the position or event: botName, the botId mapping, then the
// position origin. Without any of them the source decides, and an unknown one gives "": a missing
// label is never passed off as a manual action.
func EventOwnerLabel(ev TradeNotificationEvent) string {
	if bot := eventBotLabel(ev); bot != "" {
		return bot
	}
	if label := originDisplayName(ev.PositionOrigin); label != "" {
		return label
	}
	return sourceDisplayName(ev.Source)
}

func sourceDisplayName(src string) string {
	switch strings.ToLower(strings.TrimSpace(src)) {
	case "ai_agent", "autopilot", "bot":
		return "AI Autopilot"
	case "mcp":
		return "Agen MCP"
	case "python_bot":
		return "Bot Python"
	case "manual", "manual_ui":
		return "Manual"
	}
	return ""
}

// otherActor names who acted when that is not the owner in the title, else "".
func otherActor(ev TradeNotificationEvent) string {
	by := BotDisplayName(ev.Actor)
	if by == "" {
		by = sourceDisplayName(ev.Source)
	}
	// "Bot Python" only says that a bot acted; the title already names which one.
	if by == EventOwnerLabel(ev) || by == "Bot Python" {
		return ""
	}
	return by
}

// hasEventActor reports whether the event names its bot or origin explicitly.
func hasEventActor(ev TradeNotificationEvent) bool {
	return eventBotLabel(ev) != "" || originDisplayName(ev.PositionOrigin) != ""
}

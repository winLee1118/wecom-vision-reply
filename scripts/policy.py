from __future__ import annotations

from dataclasses import dataclass

from config import AppConfig


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str


def decide(config: AppConfig, conversation: str, sender: str, message: str, vision_confidence: float, replies_today: int) -> PolicyDecision:
    if not config.scope.allowed_conversations:
        return PolicyDecision(False, "no_allowed_conversations_configured")
    if conversation not in config.scope.allowed_conversations:
        return PolicyDecision(False, "conversation_not_allowed")
    if vision_confidence < config.policy.minimum_vision_confidence:
        return PolicyDecision(False, "vision_confidence_too_low")
    if replies_today >= config.scope.max_auto_replies_per_day:
        return PolicyDecision(False, "daily_reply_limit_reached")
    group_rule = config.scope.group_rule_for(conversation)
    if group_rule is not None:
        allowed_senders = {item.casefold() for item in group_rule.allowed_senders}
        if "all" not in allowed_senders:
            if not sender.strip():
                return PolicyDecision(False, "group_sender_required")
            if sender.strip().casefold() not in allowed_senders:
                return PolicyDecision(False, "group_sender_not_allowed")
        if group_rule.require_mention:
            mention_aliases = group_rule.mention_aliases or config.account.mention_aliases
            if not mention_aliases:
                return PolicyDecision(False, "group_mention_aliases_missing")
            content = message.casefold()
            if not any(alias.casefold() in content for alias in mention_aliases):
                return PolicyDecision(False, "group_mention_required")
    content = message.casefold()
    if any(term.casefold() in content for term in config.policy.sensitive_terms):
        return PolicyDecision(False, "sensitive_content_requires_human")
    return PolicyDecision(True, "allowed")

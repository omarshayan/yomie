#!/usr/bin/env python3
"""
generate.py — Generate the next episode of Omar's Japan trip arc.

Usage:
    python scripts/generate.py              # auto-advance to next episode
    python scripts/generate.py --episode 3  # generate a specific episode
    python scripts/generate.py --dry-run    # print without saving
"""

import sys
import json
import random
import argparse
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import anthropic
from dotenv import load_dotenv
from lib.db import (get_conn, load_known_kanji, load_recent_grammar_tags,
                    load_recent_passages, load_recent_vocab_surfaces, load_seen_lemmas,
                    load_next_arc_episode, load_episode_history, save_passage)
from lib.kanji import (strip_honorific_tokens, find_violations, get_kanji, is_kanji, find_sentence, split_sentences,
                       group_tokens_into_sentences, terminate_lines, sentences_spanning_lines,
                       restore_terminal_tokens, drop_label_tokens, SPEAKER_LABEL_RE)
from lib.tts import generate_passage_audio
from lib.pitch import apply_pitch

load_dotenv()

MODEL           = "claude-sonnet-4-6"   # bulk tasks: scout, annotate, breakdowns, attribute
MODEL_HARD      = "claude-opus-4-7"     # constrained reasoning: generate + repair
MODEL_PROOFREAD = "claude-opus-4-7"     # grammar review
MAX_REPAIRS = 8
SOFT_VIOLATION_LIMIT = 0

# ── Episodes ───────────────────────────────────────────────────────────────────
# Every episode is a scene script: a transactional exchange Shaya must get
# through. Sequenced against the Oct 24 – Nov 7 itinerary
# (Narita → Tokyo → Osaka → Takamatsu → Shodoshima → Okayama → Tokyo).
#
# Episode = {
#   "slug":                str,
#   "situation":           str,   # one line, where and what
#   "can_do":              str,   # what Shaya must be able to accomplish
#   "speakers":            [{"name": str, "register": str}],  # first is always シャヤ
#   "pinned_staff_lines":  [str], # reproduced verbatim in the passage
#   "customer_functions":  [str], # what シャヤ must accomplish, model picks the wording
#   "target_turns":        int,
#   "register_mode":       str,   # "service" (default) or "casual"
# }
SHAYA = {"name": "シャヤ", "register": "です/ます"}


def _ep(slug, situation, can_do, counterpart, pinned, functions, required,
        target_turns=14, register_mode="service", counterpart_register="敬語",
        variation_count=3):
    return {
        "slug": slug,
        "situation": situation,
        "can_do": can_do,
        "speakers": [SHAYA, {"name": counterpart, "register": counterpart_register}],
        "pinned_staff_lines": pinned,
        "customer_functions": functions,
        "required_words": required,
        "target_turns": target_turns,
        "register_mode": register_mode,
        "variation_count": variation_count,
    }


ARC_EPISODES = [
    # ── Arrival and transit ──
    _ep("immigration",
        "Immigration and customs at Narita airport",
        "get through immigration: state his purpose, his length of stay, and where he is staying",
        "入国審査官",
        ["滞在の目的は何ですか", "何日間滞在しますか", "こちらに指を置いてください"],
        ["state that it's tourism", "state the length of stay", "give the hotel address",
         "answer whether he's carrying food"],
        ["観光", "滞在", "目的", "住所", "何日間", "食べ物", "指"]),

    _ep("nex_ticket",
        "Buying a Narita Express ticket at the ticket counter",
        "buy a reserved ticket into the city and find the right platform",
        "駅員",
        ["何名様ですか", "指定席になります", "こちらのホームからです"],
        ["ask for a ticket to Shinjuku", "ask what time it leaves", "confirm which platform",
         "ask if his suitcase is a problem"],
        ["切符", "指定席", "何時", "荷物", "出発"]),

    _ep("platform_check",
        "Confirming a train on the platform before boarding",
        "confirm this is the right train and get on the right car",
        "駅員",
        ["この電車は止まりません", "次の電車をご利用ください"],
        ["ask whether this train stops at his station", "ask which car to board",
         "ask how many stops"],
        ["電車", "止まる", "車両", "駅", "次"]),

    _ep("ic_card",
        "Topping up an IC card at a station window",
        "add money to his IC card and know where it works",
        "駅員",
        [],
        ["ask how to add money", "state an amount", "ask whether it works on the bus"],
        ["千円", "円", "使う", "入れる"]),

    _ep("hotel_checkin",
        "Checking into the hotel with a reservation",
        "check in, hand over his passport, and get the practical details he needs",
        "フロント",
        ["お名前をうかがえますか", "パスポートをお願いします", "こちらにご記入ください",
         "何かご質問はございますか"],
        ["say he has a reservation", "give his name", "ask what floor",
         "ask what time breakfast starts", "ask about luggage storage on checkout day"],
        ["予約", "部屋", "階", "号室", "朝食", "名前", "荷物", "何時"],
        target_turns=14),

    # ── Daily errands ──
    _ep("konbini",
        "At the register of a convenience store",
        "get through the register questions without freezing",
        "店員",
        ["いらっしゃいませ", "袋はご利用ですか", "お箸はおつけしますか", "温めますか",
         "ポイントカードはお持ちですか"],
        ["decline the bag", "accept chopsticks", "ask for it heated", "pay by card"],
        ["袋", "箸", "温める", "会計"],
        target_turns=12),

    _ep("drugstore",
        "At a drugstore, describing a symptom and buying medicine",
        "describe what's wrong and buy the right thing",
        "店員",
        ["どうされましたか", "こちらがよく効きます"],
        ["say he has a headache", "say it started yesterday", "ask how many to take",
         "ask whether it makes you sleepy"],
        ["頭", "痛い", "薬", "昨日", "眠い", "飲む"]),

    # ── Eating ──
    _ep("restaurant_entry",
        "Being seated at a restaurant",
        "get seated: say how many people and state a seating preference",
        "店員",
        ["何名様ですか", "カウンターとテーブル、どちらがよろしいですか", "少々お待ちください",
         "こちらへどうぞ"],
        ["say two people", "state a preference", "ask roughly how long the wait is"],
        ["二名", "席", "待つ", "時間"]),

    _ep("ordering",
        "Ordering a set meal at a restaurant table",
        "order a full meal, including asking for a recommendation and adding to the order",
        "店員",
        ["ご注文はお決まりですか", "かしこまりました", "以上でよろしいですか"],
        ["ask what's recommended", "order", "ask for water", "add one more item"],
        ["注文", "定食", "水", "以上", "決まる"],
        target_turns=14),

    _ep("ramen_machine",
        "At a ramen shop: the ticket machine, then handing the ticket to the staff",
        "work the ticket machine and specify how he wants the bowl",
        "店員",
        ["麺の硬さはいかがなさいますか", "券をこちらへどうぞ"],
        ["ask how the machine works", "ask what a button means", "state a noodle firmness",
         "add a topping"],
        ["券", "麺", "硬さ", "使い方", "追加"]),

    _ep("izakaya",
        "At an izakaya: drinks first, then ordering food in rounds",
        "run a whole izakaya visit — drinks, food, a second round, last order",
        "店員",
        ["お飲み物は何になさいますか", "ただいまお持ちします", "ラストオーダーのお時間です"],
        ["order a first drink", "ask what the お通し is", "order two dishes",
         "order another round", "ask for the last order time"],
        ["飲み物", "お通し", "料理", "注文", "時間"],
        target_turns=16),

    _ep("ingredients",
        "Asking what is in a dish before ordering it",
        "find out what's in a dish and whether it can be adjusted",
        "店員",
        [],
        ["ask what's in it", "ask whether it contains pork", "ask if it's spicy",
         "ask whether it can be made without something"],
        ["材料", "豚肉", "辛い", "入る", "抜く"]),

    _ep("paying",
        "Settling the bill at the end of a meal",
        "ask for the bill, split it, and pay by card",
        "店員",
        ["お会計は〜になります", "ご一緒でよろしいですか", "お支払い方法はいかがなさいますか",
         "レシートはご利用ですか"],
        ["ask for the bill", "ask to split", "pay by card", "take the receipt"],
        ["会計", "別々", "支払い", "領収書"],
        target_turns=12),

    # ── Shopping ──
    _ep("secondhand_clothes",
        "In a secondhand clothing shop, asking about sizes and trying something on",
        "try something on, ask for a different size, and leave politely without buying",
        "店員",
        ["ご試着なさいますか", "申し訳ございません、そちらは在庫がございません"],
        ["ask if he can try it on", "ask for a different size",
         "ask whether it's a men's or women's cut", "decide not to buy politely"],
        ["試着", "在庫", "服", "男性", "女性", "大きい", "小さい"]),

    _ep("taxfree",
        "At the tax-free counter of a department store",
        "complete a tax-free purchase with his passport",
        "店員",
        ["パスポートをお願いします", "こちらは開封しないでください"],
        ["ask whether tax-free applies", "hand over the passport",
         "ask what the minimum spend is"],
        ["免税", "開封", "金額", "以上"]),

    _ep("stock_check",
        "Asking a shop assistant whether an item is in stock",
        "describe what he wants and find out where he can actually get it",
        "店員",
        [],
        ["describe what he's looking for", "ask whether they have it",
         "ask when it'll be restocked", "ask whether another branch has it"],
        ["在庫", "入荷", "探す", "他"]),

    # ── Longer transit ──
    _ep("shinkansen",
        "At the みどりの窓口, buying a shinkansen ticket with a large suitcase",
        "buy a reserved seat and sort out oversized luggage",
        "みどりの窓口",
        ["指定席と自由席、どちらになさいますか", "特大荷物のスペースはご予約が必要です"],
        ["ask for a reserved seat to Okayama", "ask about a window seat",
         "ask where to put a suitcase", "ask what time it arrives"],
        ["指定席", "自由席", "特大", "荷物", "窓側", "到着", "予約"]),

    _ep("ferry_ticket",
        "Buying a ferry ticket to Tonosho on Shodoshima",
        "buy a ferry ticket and know when and where to board",
        "窓口",
        [],
        ["ask for a ticket", "ask what time the next one leaves",
         "ask how long the crossing takes", "ask where to board"],
        ["切符", "船", "何時", "時間", "乗り場", "出発"]),

    _ep("rental_car",
        "Picking up a rental car at the ORIX counter",
        "complete a rental car pickup: paperwork, insurance, fuel policy, return time",
        "店員",
        ["国際運転免許証をお願いします", "満タン返しでお願いします", "ご返却は何時のご予定ですか"],
        ["give his name and reservation", "hand over the IDP",
         "confirm the insurance he selected", "ask about the fuel policy",
         "state the return time", "ask what to do if it's late"],
        ["予約", "名前", "免許証", "保険", "満タン返し", "返却", "何時", "遅れる"],
        target_turns=16),

    _ep("gas_station",
        "Filling up the rental car at a gas station",
        "ask for a full tank, pay cash, and get a receipt",
        "店員",
        ["レギュラー満タンでよろしいですか"],
        ["ask for a full tank of regular", "pay by cash", "ask for a receipt"],
        ["満タン", "現金", "領収書"]),

    # ── Events ──
    _ep("livehouse",
        "At the door of a live house in Shibuya",
        "get in the door: name on the list, drink charge, and where things are",
        "スタッフ",
        ["ドリンク代は別途500円いただきます", "整理番号順にご入場いただきます"],
        ["give his name for the ticket", "pay the drink charge",
         "ask where the merch table is", "ask what time the first act starts"],
        ["名前", "代", "別途", "整理番号", "入場", "物販", "何時"]),

    _ep("usj_staff",
        "Asking a park attendant for help at Universal Studios Japan",
        "get oriented in the park and understand the ride options",
        "クルー",
        [],
        ["ask where an area entrance is", "ask the current wait time",
         "ask whether an express pass covers a ride", "ask about single rider"],
        ["入口", "待ち時間", "乗り物", "使える"]),

    # ── When it goes wrong ──
    _ep("directions",
        "Lost on the street, stopping a passerby to ask the way",
        "stop a stranger, get directions, and confirm he understood them",
        "通行人",
        [],
        ["apologize for stopping them", "ask how to get to a station",
         "ask whether it's walkable", "repeat the directions back to confirm"],
        ["駅", "道", "歩く", "曲がる", "意味"],
        counterpart_register="丁寧"),

    _ep("wrong_order",
        "The wrong dish has arrived at the table",
        "say the order is wrong without being rude, and get it fixed",
        "店員",
        ["大変申し訳ございません", "すぐにお取り替えいたします"],
        ["say this isn't what he ordered", "say what he ordered", "accept the fix"],
        ["注文", "違う", "取り替え", "料理"]),

    _ep("room_key",
        "The hotel room key doesn't work, back at the front desk",
        "report the problem and get it resolved",
        "フロント",
        ["恐れ入ります", "ただいま確認いたします"],
        ["say the key doesn't work", "give the room number", "ask them to check"],
        ["鍵", "部屋", "号室", "確認", "開く"]),

    _ep("bar_smalltalk",
        "Talking to another customer at a bar after a show",
        "hold a real casual conversation about himself with a stranger",
        "客",
        [],
        ["say where he's from", "say how long he's staying",
         "say what band he came to see", "ask what they recommend listening to",
         "say he doesn't speak much Japanese yet"],
        ["出身", "国", "週間", "音楽", "日本語", "上手"],
        target_turns=16, register_mode="casual", counterpart_register="タメ口"),
]

# Which setting each scene belongs to. The episode list follows the itinerary, so
# scenes of a kind sit together (8–13 are all eating) — and consecutive same-setting
# scenes recycle the same vocabulary: いらっしゃいませ / お願いします / 一つ /
# かしこまりました. The scheduler uses this to interleave settings instead.
EPISODE_DOMAIN = {
    "immigration": "transit", "nex_ticket": "transit", "platform_check": "transit",
    "ic_card": "transit", "hotel_checkin": "stay",
    "konbini": "errands", "drugstore": "errands",
    "restaurant_entry": "eating", "ordering": "eating", "ramen_machine": "eating",
    "izakaya": "eating", "ingredients": "eating", "paying": "eating",
    "secondhand_clothes": "shopping", "taxfree": "shopping", "stock_check": "shopping",
    "shinkansen": "transit", "ferry_ticket": "transit", "rental_car": "transit",
    "gas_station": "transit",
    "livehouse": "events", "usj_staff": "events",
    "directions": "trouble", "wrong_order": "trouble", "room_key": "trouble",
    "bar_smalltalk": "social",
}
for _ep_d in ARC_EPISODES:
    _ep_d["domain"] = EPISODE_DOMAIN.get(_ep_d["slug"], "other")
_missing = [e["slug"] for e in ARC_EPISODES if e["domain"] == "other"]
assert not _missing, f"episodes with no domain: {_missing}"



# ── Variation scheduling ───────────────────────────────────────────────────────
# Hearing an interaction once isn't enough, so each scene gets several distinct
# encounters. Spacing them is the point: a variation read yesterday teaches
# nothing, one read next week is a real retrieval test.

VARIATION_PROFILES = ["A", "B", "C"]

VARIATION_PROFILE_DESC = {
    "A": ("standard",
          "Everything goes as expected. This is the canonical run of the scene — "
          "no complications, no misunderstandings."),
    "B": ("complication",
          "Something is off: the item is out of stock, the reservation isn't found, "
          "the staff asks an unanticipated question, the price differs from "
          "expectation, or the machine doesn't take his card. Pick ONE and make it "
          "concrete. シャヤ must handle it and still accomplish the goal."),
    "C": ("comprehension breakdown",
          "The counterpart speaks quickly or uses an unfamiliar phrase and シャヤ "
          "does not catch it. He must ask for repetition, confirm back what he "
          "thinks he heard, or admit he didn't understand — and still accomplish "
          "the goal. The breakdown is the substance of this take, not a garnish."),
}

MIN_SEEN_BEFORE_VARIATIONS = 8   # episodes that must be seen before variations unlock
VARIATION_SPACING_DAYS = 5       # a take must be this old before it can be varied


def profile_for_take(take_index):
    """Take 0 → A, take 1 → B, take 2 → C, then cycle."""
    return VARIATION_PROFILES[take_index % len(VARIATION_PROFILES)]


def pick_next_episode(history, now=None):
    """Choose what to generate next.

    Returns (episode_index, profile, previous_takes, reason) or
    (None, None, [], reason) when nothing is eligible.

    Rules, in order:
      1. Prefer an unseen episode — a scene never read beats a re-run.
      2. Variations unlock only once MIN_SEEN_BEFORE_VARIATIONS episodes are seen.
      3. Interleave settings: among due variations, prefer one whose domain differs
         from the last passage. (This used to be "never two variations in a row" —
         but once every episode is seen only variations are left, so that rule
         blocked generation for good after the first one.)
      4. A variation is only eligible if its episode's most recent take was read
         at least VARIATION_SPACING_DAYS ago, and the episode still has takes
         left in its variation_count.
    """
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)

    takes = {}
    for h in history:
        takes.setdefault(h["episode"], []).append(h)
    seen = {e for e in takes if e < len(ARC_EPISODES)}

    unseen = [i for i in range(len(ARC_EPISODES)) if i not in takes]
    if unseen:
        # Interleave settings: four eating scenes back to back (8–11) shared a third
        # of their vocabulary. Prefer the first unseen episode whose domain differs
        # from the last two passages; fall back to plain order when none does.
        recent = [ARC_EPISODES[h["episode"]]["domain"] for h in history[-2:]
                  if h.get("episode") is not None and h["episode"] < len(ARC_EPISODES)]
        i = next((j for j in unseen if ARC_EPISODES[j]["domain"] not in recent), unseen[0])
        why = "" if i == unseen[0] else f", {ARC_EPISODES[i]['domain']} after {'/'.join(recent)}"
        return i, profile_for_take(0), [], f"unseen episode {i + 1}{why}"

    if len(seen) < MIN_SEEN_BEFORE_VARIATIONS:
        return None, None, [], (
            f"variations locked — {len(seen)}/{MIN_SEEN_BEFORE_VARIATIONS} episodes seen")

    cutoff = now - timedelta(days=VARIATION_SPACING_DAYS)
    candidates = []
    for i, eps_takes in takes.items():
        if i >= len(ARC_EPISODES):
            continue
        ep = ARC_EPISODES[i]
        if len(eps_takes) >= ep.get("variation_count", 3):
            continue
        newest = max(t["read_at"] for t in eps_takes)
        if newest.tzinfo is None:
            newest = newest.replace(tzinfo=timezone.utc)
        if newest > cutoff:
            continue
        candidates.append((newest, i, eps_takes))

    if not candidates:
        soonest = None
        for i, eps_takes in takes.items():
            if i >= len(ARC_EPISODES) or len(eps_takes) >= ARC_EPISODES[i].get("variation_count", 3):
                continue
            newest = max(t["read_at"] for t in eps_takes)
            if newest.tzinfo is None:
                newest = newest.replace(tzinfo=timezone.utc)
            days = (now - newest).days
            if soonest is None or days > soonest[0]:
                soonest = (days, i)
        detail = (f"newest eligible was read {soonest[0]} day(s) ago, "
                  f"needs {VARIATION_SPACING_DAYS}") if soonest else "no episodes have takes left"
        return None, None, [], f"no variation is due — {detail}"

    last = history[-1] if history else None
    last_domain = (ARC_EPISODES[last["episode"]]["domain"]
                   if last and last.get("episode") is not None and last["episode"] < len(ARC_EPISODES) else None)
    # Other settings first, then the oldest take.
    candidates.sort(key=lambda c: (ARC_EPISODES[c[1]]["domain"] == last_domain, c[0]))
    _, i, eps_takes = candidates[0]
    profile = profile_for_take(len(eps_takes))
    previous = [t["raw_text"] for t in eps_takes]
    return i, profile, previous, (
        f"variation {profile} of episode {i + 1} — last read "
        f"{(now - candidates[0][0].replace(tzinfo=candidates[0][0].tzinfo or timezone.utc)).days} day(s) ago")


# ── Kana whitelist ─────────────────────────────────────────────────────────────
# The kanji rule stays hard. It gets a table.
#
# Some vocabulary is obligatory: you cannot check into a hotel without 予約, and
# you cannot clear immigration without 滞在. When such a word contains a kanji
# outside the approved set, the old prompt told the model to change the subject —
# which is exactly why passages drifted away from transactions and toward
# atmosphere. Whitelisted words are written in KANA instead, and the kanji form
# is preserved in the annotation so the hover card can still show it.
#
# The whitelist is DERIVED at load time from the episode scripts themselves
# (pinned staff lines + any Japanese in the customer functions) unioned with
# CORE_PHRASE_EXEMPT. Nothing else is ever whitelisted — a word that is
# out-of-set and not on the table is rejected exactly as before.

# Dictionary form → kana reading. This is a READING dictionary, not the
# whitelist: it exists so the derivation can segment the scripts into words and
# know how to spell each one in kana. Membership of the whitelist is computed.
SERVICE_LEXICON = {
    # People / roles
    "入国審査官": "にゅうこくしんさかん", "入国": "にゅうこく", "審査": "しんさ",
    "駅員": "えきいん", "店員": "てんいん", "窓口": "まどぐち", "客": "きゃく",
    "通行人": "つうこうにん",
    # Immigration
    "滞在": "たいざい", "目的": "もくてき", "何日間": "なんにちかん", "日間": "にちかん",
    "指": "ゆび", "置く": "おく",
    # Tickets / transit
    "何名様": "なんめいさま", "名様": "めいさま", "指定席": "していせき", "指定": "してい",
    "自由席": "じゆうせき", "自由": "じゆう", "電車": "でんしゃ", "止まる": "とまる",
    "次": "つぎ", "利用": "りよう", "特大": "とくだい", "荷物": "にもつ",
    "返却": "へんきゃく", "何時": "なんじ",
    # Hotel
    "名前": "なまえ", "願う": "ねがう", "記入": "きにゅう", "質問": "しつもん",
    # Konbini / shop
    "袋": "ふくろ", "箸": "はし", "温める": "あたためる", "持つ": "もつ",
    "効く": "きく", "試着": "しちゃく", "申し訳": "もうしわけ", "在庫": "ざいこ",
    "開封": "かいふう",
    # Restaurant
    "少々": "しょうしょう", "待つ": "まつ", "注文": "ちゅうもん", "決まる": "きまる",
    "以上": "いじょう", "麺": "めん", "硬さ": "かたさ", "硬い": "かたい", "券": "けん",
    "飲み物": "のみもの", "飲む": "のむ", "物": "もの", "お通し": "おとおし",
    "会計": "かいけい", "一緒": "いっしょ", "支払い": "しはらい", "支払う": "しはらう",
    "方法": "ほうほう", "取り替え": "とりかえ", "取り替える": "とりかえる",
    # Car
    "国際運転免許証": "こくさいうんてんめんきょしょう", "国際": "こくさい",
    "運転": "うんてん", "免許証": "めんきょしょう", "免許": "めんきょ",
    "満タン返し": "まんタンがえし", "満タン": "まんタン",
    # Live house
    "代": "だい", "別途": "べっと", "円": "えん", "整理番号": "せいりばんごう",
    "整理": "せいり", "番号": "ばんごう", "順": "じゅん", "入場": "にゅうじょう",
    # Trouble
    "大変": "たいへん", "恐れ入る": "おそれいる", "確認": "かくにん",
    # Generic service vocabulary
    "時間": "じかん", "予約": "よやく", "必要": "ひつよう", "予定": "よてい",
    "大丈夫": "だいじょうぶ", "案内": "あんない", "説明": "せつめい", "場所": "ばしょ",
    "値段": "ねだん", "現金": "げんきん", "領収書": "りょうしゅうしょ",
    "準備": "じゅんび", "用意": "ようい", "無料": "むりょう", "有料": "ゆうりょう",
    "到着": "とうちゃく", "出発": "しゅっぱつ", "失礼": "しつれい", "階": "かい",
    "朝食": "ちょうしょく", "部屋": "へや", "住所": "じゅうしょ",

    # Readings for the episodes' `required_words` — the scene-obligatory
    # vocabulary. Same rule as everything else here: this is a reading
    # dictionary, membership of the whitelist is still derived.

    # Immigration / transit
    "観光": "かんこう", "食べ物": "たべもの", "切符": "きっぷ", "車両": "しゃりょう",
    "駅": "えき", "千円": "せんえん", "使う": "つかう", "入れる": "いれる",
    "使える": "つかえる", "号室": "ごうしつ", "窓側": "まどがわ", "船": "ふね",
    "乗り場": "のりば", "乗り物": "のりもの", "待ち時間": "まちじかん", "週間": "しゅうかん",
    "入口": "いりぐち",
    # Health
    "頭": "あたま", "痛い": "いたい", "薬": "くすり", "昨日": "きのう", "眠い": "ねむい",
    # Eating
    "二名": "にめい", "席": "せき", "定食": "ていしょく", "水": "みず",
    "使い方": "つかいかた", "追加": "ついか", "料理": "りょうり", "材料": "ざいりょう",
    "豚肉": "ぶたにく", "辛い": "からい", "入る": "はいる", "抜く": "ぬく",
    "別々": "べつべつ",
    # Shopping
    "服": "ふく", "男性": "だんせい", "女性": "じょせい", "大きい": "おおきい",
    "小さい": "ちいさい", "免税": "めんぜい", "金額": "きんがく", "入荷": "にゅうか",
    "探す": "さがす", "他": "ほか", "物販": "ぶっぱん",
    # Car / trouble
    "保険": "ほけん", "遅れる": "おくれる", "道": "みち", "歩く": "あるく",
    "曲がる": "まがる", "意味": "いみ", "違う": "ちがう", "鍵": "かぎ", "開く": "あく",
    # Small talk
    "出身": "しゅっしん", "国": "くに", "音楽": "おんがく", "日本語": "にほんご",
    "上手": "じょうず",
}

# High-frequency service words that must survive regardless of which episode is
# being generated. Exempt from BOTH the kanji rule (they join the kana whitelist
# whenever their kanji are out of set) and the novelty penalty (repetition across
# passages is the point — these are the phrases that have to become automatic).
CORE_PHRASE_EXEMPT = [
    "お願いします", "大丈夫", "予約", "会計", "注文", "確認", "案内", "説明",
    "質問", "名前", "荷物", "時間", "場所", "値段", "支払い", "現金",
    "領収書", "番号", "準備", "用意", "必要", "無料", "有料", "到着",
    "出発", "利用", "予定", "失礼", "大変", "一緒",
]

_HIRAGANA = set(chr(c) for c in range(0x3041, 0x3097))


def _kana_stems(kanji_form, kana_form):
    """Split a (kanji, kana) pair into a replaceable stem plus shared okurigana.

    置く/おく → ("置", "お")            温める/あたためる → ("温", "あたた")
    滞在/たいざい → ("滞在", "たいざい")  (no okurigana — exact match)

    Replacement operates on the stem so inflected forms in the passage
    (置いて, 温めます, 止まりません) are rewritten correctly."""
    n = 0
    while (n < len(kanji_form) - 1 and n < len(kana_form) - 1
           and kanji_form[-1 - n] == kana_form[-1 - n]
           and kanji_form[-1 - n] in _HIRAGANA):
        n += 1
    return (kanji_form[:len(kanji_form) - n], kana_form[:len(kana_form) - n])


def _is_okurigana(text, pos):
    """True if `text[pos]` is hiragana — i.e. an inflection could live there."""
    return pos < len(text) and text[pos] in _HIRAGANA


_LEX_BY_LENGTH = None


def _lexicon_sorted():
    global _LEX_BY_LENGTH
    if _LEX_BY_LENGTH is None:
        _LEX_BY_LENGTH = sorted(SERVICE_LEXICON, key=len, reverse=True)
    return _LEX_BY_LENGTH


def segment_known_words(text):
    """Longest-match segmentation of `text` against SERVICE_LEXICON.

    Returns (matched_words, uncovered_kanji). No morphological analyser is
    available in this project, so segmentation is dictionary-driven; the
    uncovered set is reported so a lexicon gap is loud rather than silent."""
    matched, i = [], 0
    uncovered = []
    while i < len(text):
        for w in _lexicon_sorted():
            stem = _kana_stems(w, SERVICE_LEXICON[w])[0]
            if text.startswith(w, i):
                matched.append(w)
                i += len(w)
                break
            # A stem match stands in for an inflected form, so it is only valid
            # where okurigana actually follows. Without this, 大きい's stem 大
            # swallows the 大 of 大変 and leaves 変 uncovered.
            if stem and stem != w and text.startswith(stem, i) and _is_okurigana(text, i + len(stem)):
                matched.append(w)
                i += len(stem)
                break
        else:
            if is_kanji(text[i]):
                uncovered.append(text[i])
            i += 1
    return matched, uncovered


def audit_prompt_examples(known_set, whitelist):
    """Every Japanese example the model is told to REPRODUCE must itself satisfy
    the kanji rule. It doesn't police itself: the trailing-setup hint used to read
    「ちょっとお伺いしたいんですが…」, the model copied it faithfully, 伺 is out of
    set, and the repair was discarded every single time — the shortfall it was
    supposed to fix therefore never got fixed.

    Concept labels in the English instructions (相槌, 尊敬語, 謙譲語) are exempt:
    they name ideas, they are never written into a script."""
    exempt = set("相槌尊敬語謙譲言")
    offenders = {}
    sources = {"SPOKEN_FEATURES_BLOCK": SPOKEN_FEATURES_BLOCK,
               "CASUAL_REGISTER": CASUAL_REGISTER}
    for tag, desc in GRAMMAR_POOL:
        sources[f"GRAMMAR_POOL[{tag}]"] = desc
    for pat, desc in N5_N4_PATTERNS:
        sources[f"N5_N4_PATTERNS[{pat}]"] = pat + " " + desc
    for k, v in _SHORTFALL_HINTS.items():
        sources[f"_SHORTFALL_HINTS[{k}]"] = v
    for name, text in sources.items():
        rewritten, _ = apply_kana_whitelist(text, whitelist)
        bad = sorted({k for k in get_kanji(rewritten)
                      if k not in known_set and k not in exempt})
        if bad:
            offenders[name] = bad
    return offenders


def build_kana_whitelist(known_set, warn=True):
    """Derive the kana whitelist from the episode scripts + CORE_PHRASE_EXEMPT.

    Returns {dictionary_form: {"kanji": str, "kana": str,
                               "stem_kanji": str, "stem_kana": str}}"""
    sources = list(CORE_PHRASE_EXEMPT)
    for ep in ARC_EPISODES:
        sources.extend(ep["pinned_staff_lines"])
        sources.extend(ep["customer_functions"])
        sources.extend(ep["required_words"])

    whitelist = {}
    gaps = set()
    for src in sources:
        # Only Japanese runs are meaningful; the English function glosses
        # contribute nothing but are scanned anyway, per spec.
        for run in re.findall(r'[一-鿿぀-ゟ゠-ヿ]+', src):
            words, uncovered = segment_known_words(run)
            gaps.update(uncovered)
            for w in words:
                if w in whitelist:
                    continue
                if any(k not in known_set for k in get_kanji(w)):
                    kana = SERVICE_LEXICON[w]
                    sk, skana = _kana_stems(w, kana)
                    whitelist[w] = {"kanji": w, "kana": kana,
                                    "stem_kanji": sk, "stem_kana": skana}
    if warn:
        stems = {}
        for w, e in whitelist.items():
            stems.setdefault(e["stem_kanji"], []).append(w)
        clashes = {k: v for k, v in stems.items() if len(v) > 1}
        if clashes:
            print(f"  WARNING: whitelist stem collision — in-place rewrite is ambiguous: {clashes}")
    if warn and gaps:
        unknown_gaps = sorted(g for g in gaps if g not in known_set)
        if unknown_gaps:
            print(f"  WARNING: kanji in episode scripts with no SERVICE_LEXICON entry "
                  f"and not in the approved set: {''.join(unknown_gaps)}")
    return whitelist


def apply_kana_whitelist(text, whitelist):
    """Rewrite every whitelisted word in `text` to its kana form, in place.

    Longest stem first so 満タン返し wins over 満タン. Returns (text, [words])."""
    applied = []
    for w in sorted(whitelist, key=lambda x: len(whitelist[x]["stem_kanji"]), reverse=True):
        e = whitelist[w]
        stem = e["stem_kanji"]
        if not stem or stem not in text:
            continue
        if stem == e["kanji"]:
            text = text.replace(stem, e["stem_kana"])   # no okurigana — exact word
            applied.append(w)
            continue
        # Inflected word: only rewrite where okurigana actually follows, so a
        # one-kanji stem can't eat the same kanji inside an unrelated compound.
        out, i, hit = [], 0, False
        while i < len(text):
            if text.startswith(stem, i) and _is_okurigana(text, i + len(stem)):
                out.append(e["stem_kana"])
                i += len(stem)
                hit = True
            else:
                out.append(text[i])
                i += 1
        text = "".join(out)
        if hit:
            applied.append(w)
    return text, applied


def pinned_lines_for(episode, whitelist):
    """The pinned staff lines as the passage must actually contain them.

    A pinned line may itself hold an out-of-set kanji (滞在, 予約, 免許証 …), so the
    kana rewrite is applied to the pinned line FIRST. The model is then shown the
    rewritten form, reproduces that verbatim, and "reproduce exactly" no longer
    contradicts the kanji rule. This is also the form the proofreader checks for."""
    return [apply_kana_whitelist(line, whitelist)[0]
            for line in episode["pinned_staff_lines"]]


def mark_kana_forced(tokens, whitelist):
    """Phase 8 hook: a token written in kana only because of the whitelist keeps
    the KANJI form as its dictionary form and is flagged, so the hover card can
    still show the real spelling. This is the only place the kanji appears."""
    # EXACT dictionary-form match only. A stem-prefix fallback looks tempting but
    # is catastrophically loose: 開く's stem is あ, so it claimed あの and
    # ありがとうございます; 飲む's stem is の, so it claimed the particle の; and
    # 温める's stem あたた claimed あたたかい, a different word. The annotator
    # already normalises `base` to the dictionary form, so exact matching is both
    # sufficient and safe.
    by_kana = {e["kana"]: e for e in whitelist.values() if len(e["kana"]) >= 2}
    for tok in tokens:
        surface = tok.get("surface") or ""
        base = tok.get("base") or surface
        if tok.get("pos") in ("particle", "auxiliary"):
            continue
        entry = by_kana.get(base) or by_kana.get(surface)
        if entry is None:
            continue
        tok["kana_forced"] = True
        tok["kana_form"] = base
        tok["base"] = entry["kanji"]
        if not tok.get("base_reading"):
            tok["base_reading"] = entry["kana"]
    return tokens


def whitelist_prompt_block(whitelist):
    if not whitelist:
        return "(none for this episode)"
    return "、".join(f'{e["kanji"]}→{e["kana"]}' for e in whitelist.values())

# Grammar structures to bias toward
GRAMMAR_POOL = [
    ("te-iru-ongoing",   "ている as ONGOING ACTION (歩いている, 待っている)"),
    ("te-iru-resultant", "ている as RESULTANT STATE (落ち着いている, 開いている)"),
    ("te-iku",           "ていく — action moving forward/away from now"),
    ("te-kuru",          "てくる — action that has been building and arrives toward now"),
    ("nagara",           "ながら — simultaneous action, same subject"),
    ("tai",              "たい — want to (treat as feeling adjective, not just desire)"),
    ("temo",             "ても — even if / concessive"),
    ("tara",             "たら — conditional (when/if X happens)"),
    ("node",             "ので — reason, softer than から"),
    ("ba",               "ば — conditional (if X were the case)"),
    ("ne-confirmation",  "ね — confirmation / shared-knowledge particle. NOT register-restricted: "
                         "it attaches to any predicate and inherits its politeness "
                         "(帰るね／帰りますね／お帰りになりますね)"),
    ("yo-assertion",     "よ — asserting something the listener doesn't yet know (よね = よ + ね)"),
    ("kke",              "っけ — half-remembered fact (何時からだっけ／何時からでしたっけ)"),
]

# Late-N5 / early-N4 grammar patterns to deliberately introduce (2–3 per passage),
# arising naturally from the scene. Surfaced afterwards in the 新しい文法 section.
N5_N4_PATTERNS = [
    ("〜てもいいですか",      "asking permission (\"is it okay to ~?\")"),
    ("〜てからにします",      "do X first, then ~ (sequencing)"),
    ("〜んですが／〜んですけど", "soft lead-in before a request or question"),
    ("〜ほうがいい",          "recommendation / which is better"),
    ("〜のが好きです",        "の nominalizer for stating preferences"),
    ("〜らしい",             "hearsay — \"apparently / I heard ~\""),
    ("そうですね／なるほど",   "natural response fillers (agreeing, taking it in)"),
    ("〜すぎる",             "too much of something (高すぎる, おおすぎる)"),
    ("まだ〜ていません",      "haven't done ~ yet"),
    ("〜ね／〜よね",          "confirmation-seeking — checking a shared understanding"),
    ("〜っけ",               "half-remembered fact (何時からだっけ／でしたっけ)"),
]

# Colloquial spoken register — sentence-enders, fillers, contractions, spoken
# grammar. Each episode should surface 1–2 of these naturally in dialogue or
# Shaya's inner monologue so people sound real, not textbook-clean.
CASUAL_REGISTER = """Sentence enders / fillers: ね、よ、よね、な (full range, not just ね); かな (wondering aloud); もん／もの (justifying "because…"); じゃん ("right? / isn't it"); って (casual quote/topic); わ (soft assertion).
Contractions: している→してる; てしまう→ちゃう (わすれちゃった "ended up forgetting"); ておく→とく (やっとく "do ahead of time"); なければ→なきゃ (いかなきゃ "gotta go"); てはいけない→ちゃいけない.
Spoken grammar: んだ／んです (explanation/emphasis "the thing is…"); みたい (casual "seems like", vs written ようだ); かも (< かもしれない); でしょ (< でしょう); 〜てよかった ("glad I did"); 〜ばよかった ("wish I had"); 〜といい ("would be nice if")."""

# Spoken-language features. These are the difference between a clean script and
# something that sounds like two people actually talking. Counts are minimums per
# passage and are re-checked in phase 7.
SPOKEN_FEATURES_BLOCK = """
SPOKEN-LANGUAGE FEATURES — required, not decorative.

This is speech, not written dialogue with quotation marks. Include all of
the following.

1. BACKCHANNELS (相槌) — at least 4.
   Japanese listeners respond constantly, and these take their own turns.
   Do NOT write perfectly alternating A-B-A-B dialogue; one speaker often
   holds the floor while the other produces several short responses.
     Polite: はい / ええ / はいはい / そうですね / なるほど
     Casual: うん / うんうん / へえ / ふーん / あー

2. FILLERS (フィラー) — at least 3, mostly on シャヤ's lines.
     えっと / あの / ええと / まあ / なんか / ちょっと
   そうですね also functions as a thinking pause, not only as agreement.

3. TRAILING SETUPS (言いさし) — at least 1.
   Polite Japanese requests are routinely left unfinished:
     すみません、予約してるんですけど…
     ちょっとおききしたいんですが…
   Refusals work the same way — ちょっと… is a complete decline.

4. ECHO CONFIRMATION — at least 2.
   Speakers repeat each other's words back:
     店員「二名様ですね」 → シャヤ「はい、二名です」

5. SELF-REPAIR — at least 1.
     あ、じゃなくて… / えっと、違います / あ、すみません、〜でした

6. SENTENCE-FINAL PARTICLES — use freely, matched to register.
     ね よ よね かな っけ な の
   ね is NOT register-restricted. It attaches to any predicate and inherits
   politeness from it: 帰るね / 帰りますね / お帰りになりますね
   っけ for half-remembered facts: 何時からだっけ / 何時からでしたっけ

7. NON-LEXICAL SOUNDS — あー / えー / うーん / へえ, where natural.

Do not sprinkle these evenly. Fillers and repair cluster on シャヤ.
Backchannels and echo confirmation come from both sides.

シャヤ IS NOT FLUENT — at least TWO of these per passage.

He can accomplish the task but not smoothly. Include:
  - Asking for repetition or slower speech:
      もう一度お願いします / もう少しゆっくりお願いします /
      すみません、ちょっとききとれませんでした
  - Confirming his understanding:
      〜ということですか / 〜でいいですか / つまり〜ですね
  - Admitting a gap:
      すみません、わかりません / 日本語がまだあまり上手じゃなくて
  - Working around a word he doesn't know by describing it instead of
    naming it.

These are the phrases the student will use most often in real life.
Treat them as core content, not as texture.

HONORIFIC DIRECTION:
Staff use 尊敬語 for the CUSTOMER's actions (お決まりですか / ご利用になりますか /
お持ちですか) and 謙譲語 for THEIR OWN (お持ちします / いたします / かしこまりました).
Never reverse these. Never apply 尊敬語 to the staff's own actions.
"""


client = anthropic.Anthropic()


# ── Prompt builders ────────────────────────────────────────────────────────────

def kanji_string(known_set):
    return "".join(sorted(known_set))


def pick_grammar_hint(recent_tags):
    candidates = [(tag, desc) for tag, desc in GRAMMAR_POOL
                  if recent_tags.get(tag, 0) < 3]
    if not candidates:
        candidates = GRAMMAR_POOL
    return random.choice(candidates)


def format_violations(text, violations):
    lines = []
    for v in violations:
        sentence = find_sentence(text, v["word"])
        unknown_str = "、".join(v["unknown_kanji"])
        lines.append(
            f'  - "{v["word"]}" — unknown kanji: {unknown_str} — in sentence: 「{sentence}」'
        )
    return "\n".join(lines)


def all_unknown_kanji(violations):
    seen = set()
    for v in violations:
        seen.update(v["unknown_kanji"])
    return seen


# ── Claude calls ───────────────────────────────────────────────────────────────

def scout_vocabulary(known_set, scene, seen=None):
    seen_block = ""
    if seen:
        # Only the words worth avoiding — the scout kept proposing the same service
        # set, which is how new vocabulary per passage fell to 19 words.
        sample = sorted(seen)
        seen_block = (
            "\n\nALREADY READ — the learner has met these words in earlier passages. "
            "At least 35 of your entries must be words NOT on this list (service formulas "
            "and words the scene cannot do without are exempt):\n" + "、".join(sample))
    system = f"""A Japanese learner knows exactly these kanji and no others:
{kanji_string(known_set)}

A word is SAFE if every kanji in it is in that list, or if it uses no kanji at all.
A word is UNSAFE if it contains even one kanji not in that list.

For the scene below, list 60 safe Japanese words/short phrases — nouns, verbs, adjectives, adverbs.
Include common particles and function words too.
Be conservative: if you're unsure whether a word's kanji are all approved, use the kana-only form or skip it.
Include a good mix so a full natural spoken exchange can be built from this list alone.

PRIORITIZE PRACTICAL, INTERACTIONAL VOCABULARY over atmospheric/descriptive words.
This scene is about a person talking to people and getting things done, not painting a picture. Weight the list toward:
- Interaction verbs: ask, answer, choose, wait, pay, look for, order, hand over, show
- Quantity & degree: more, less, a little more, a bit, bigger, smaller, enough, too much
- Question words & patterns: where, which one, how much, how many, is there ~, do you have ~
- Preference & request: I'll have ~, please give me ~, could you ~, is it okay to ~
- Common counters used naturally (人・つ・本・杯 etc., only if their kanji are approved)

LEAN HEAVILY ON KANA-ONLY WORDS — they need no kanji at all, so they are ALWAYS safe regardless of the learner's level. These are high-frequency and cost nothing:
- Katakana loanwords: メニュー、オーダー、チェックイン、フロント、サービス、サイズ、レジ、コーヒー、ミルク、etc.
- Hiragana function/social words: もしかして、どうぞ、すみません、ありがとう、おねがいします、ください、ちょっと、もう少し、どちら、いくつ、いくら、など
Include plenty of these — do not skip them just because they are "easy." They are the backbone of practical speech.

Also include, for THIS scene specifically, concrete things a learner would not yet
know: objects on the counter or table, parts of the place, menu/product words, sizes
and materials, and the adjectives and verbs that scene needs. A list of only greetings
and generic service verbs is a failure — half the list should be scene-specific.

Format: one entry per line — Japanese word only, no romanization, no English.

Scene: {scene}{seen_block}"""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=system,
        messages=[{"role": "user", "content": "List the safe vocabulary."}],
    )
    return msg.content[0].text.strip()


def validate_vocabulary(vocab_raw, known_set, whitelist=None):
    """Drop any word with out-of-set kanji — UNLESS it is on the kana whitelist,
    in which case it enters the pool in its kana form."""
    whitelist = whitelist or {}
    safe = []
    for line in vocab_raw.strip().splitlines():
        word = line.strip().split()[0] if line.strip() else ""
        if re.search(r"[A-Za-z]", word):      # English commentary leaking into the list
            continue
        if not word:
            continue
        if not find_violations(word, known_set):
            safe.append(word)
            continue
        rewritten, applied = apply_kana_whitelist(word, whitelist)
        if applied and not find_violations(rewritten, known_set):
            safe.append(rewritten)
    return safe


def generate_text(known_set, grammar_hint, episode_num, episode, vocab_list, prev_passages,
                  recent_surfaces=None, whitelist=None, profile="A", previous_takes=None):
    tag, desc = grammar_hint
    whitelist = whitelist or {}
    previous_takes = previous_takes or []

    # Pinned lines are shown to the model already kana-rewritten, so "reproduce
    # verbatim" and the kanji rule cannot contradict each other.
    pinned = pinned_lines_for(episode, whitelist)

    # Continuity only — the previous passages are context for callbacks, they are
    # NOT a format model. (Older passages are prose journal entries; this is a script.)
    context_block = ""
    if prev_passages:
        prev_lines = []
        for p in reversed(prev_passages):  # oldest first
            ep = p["arc_episode"]
            if ep is not None and ep < episode_num:
                ep_label = ARC_EPISODES[ep]["slug"] if ep < len(ARC_EPISODES) else f"episode {ep}"
                prev_lines.append(f'[{ep_label}] {p["raw_text"]}')
        if prev_lines:
            context_block = f"""
CONTINUITY ONLY — earlier scenes from this trip. Use them for natural callbacks
(a place already visited, something already bought). Do NOT copy their format:
they are older prose entries, and this episode is a script.
{chr(10).join(prev_lines)}
"""

    pattern_lines = "\n".join(f"- {p}   ({d})" for p, d in N5_N4_PATTERNS)
    grammar_block = f"""
GRAMMAR ENRICHMENT — introduce 2–3 NEW patterns:
Deliberately work in 2–3 of these late-N5 / early-N4 patterns, chosen to fit the scene. Let them ARISE from the situation — never force them or write a drill. If one doesn't fit naturally, pick another.
{pattern_lines}

Register assignment overrides grammar enrichment; do not force a casual pattern into a 敬語 line.
"""

    # Colloquial register is gated: service staff must not sound like friends.
    register_block = ""
    if episode.get("register_mode") == "casual":
        register_block = f"""
COLLOQUIAL REGISTER — this episode is casual. Both speakers talk like real people:
{CASUAL_REGISTER}
"""

    # Variation profile — a different encounter, not a rewrite.
    prof_name, prof_desc = VARIATION_PROFILE_DESC.get(profile, VARIATION_PROFILE_DESC["A"])
    variation_block = f"""
THIS ENCOUNTER — profile {profile} ({prof_name}):
{prof_desc}
"""
    if previous_takes:
        takes_block = "\n\n".join(f"[take {i + 1}]\n{t}" for i, t in enumerate(previous_takes))
        # Listing シャヤ's lines explicitly is far more actionable than "avoid this
        # wording" over a wall of script — without it his opening line came back
        # identical in all three takes.
        used = []
        for t in previous_takes:
            for sp, body in script_turns(t):
                if sp == "シャヤ" and len(body) > 8 and body not in used:
                    used.append(body)
        used_block = "\n".join(f"- {u}" for u in used) or "(none)"
        variation_block += f"""
This is a DIFFERENT ENCOUNTER, not a rewrite. The same person is doing the
same task on a different day with a different member of staff.

Pinned lines still appear verbatim.

Do NOT reuse シャヤ's phrasing from the previous variations shown below.
Find different ways to accomplish the same functions.

FORBIDDEN — シャヤ has already said each of these in an earlier take. Every one of
his substantive lines this time must be worded DIFFERENTLY. Not reordered, not
lightly edited — a different way of saying it (different verb, different politeness
strategy, different amount of hedging, different order of information):
{used_block}

Short backchannels and fixed service formulas (はい / ええ / ありがとうございます /
かしこまりました / 少々お待ちください) are expected to repeat — they are formulas.
Everything longer than a formula must be new.

Previous variations of this scene, in full (for context — do not copy):
{takes_block}
"""

    required_block = "、".join(episode["required_words"]) if episode["required_words"] else "(none)"
    speaker_lines = "\n".join(f"- {s['name']} — {s['register']}" for s in episode["speakers"])
    pinned_block = "\n".join(pinned) if pinned else "(none for this episode)"
    functions_block = "\n".join(f"- {f}" for f in episode["customer_functions"])
    exempt_block = "、".join(CORE_PHRASE_EXEMPT)

    # Variations are SUPPOSED to share vocabulary — that repetition is the whole
    # point — so anything already used in an earlier take of this same scene is
    # struck from the novelty penalty.
    novelty = set(recent_surfaces or ())
    if previous_takes:
        joined = "".join(previous_takes)
        novelty = {w for w in novelty if w not in joined}
    novelty_block = "、".join(sorted(novelty)) if novelty else "(none yet)"

    system = f"""You write Japanese scene scripts for a student learning with Heisig RTK.

FORMAT — a script, not prose:
- Speaker label, colon, line. One line per turn.
- Present tense. No narrator. No past-tense recounting. No reflection.
- At most one line of stage direction at the top, in Japanese, under 15 characters.

SCENE: {episode["situation"]}
GOAL — what シャヤ must accomplish: {episode["can_do"]}
{variation_block}
WHO シャヤ IS: a young American man on his first trip to Japan. Keep his facts
consistent — American, travelling alone, here for the first time.

SPEAKERS AND REGISTER:
{speaker_lines}

REGISTER IS NOT UNIFORM. This is the most common failure in generated Japanese
dialogue: do not flatten every speaker to the same politeness level. Staff speak
敬語 throughout and use fixed service phrases. シャヤ speaks です/ます — competent
but not fluent, short sentences, occasional hesitation, no slang.

PINNED LINES — reproduce these EXACTLY, character for character. Do not
paraphrase, do not "improve", do not vary the politeness:
{pinned_block}

シャヤ MUST accomplish each of the following in his own words:
{functions_block}

REQUIRED WORDS — this scene cannot be written without these. Use them:
{required_block}

TURN COUNT: at least {episode["target_turns"]} turns.
LENGTH: 400–600 characters.
{register_block}{grammar_block}{SPOKEN_FEATURES_BLOCK}
KANJI RULE:
- Every kanji must be in the approved set below, EXCEPT words on the kana
  whitelist, which must be written in kana.
- Do not substitute kana for any other word.
- If a NON-ESSENTIAL idea needs an unknown kanji, change what you're describing.
- Never drop a pinned line or an assigned function to satisfy this rule.

Approved kanji:
{kanji_string(known_set)}

Kana whitelist (write these in kana):
{whitelist_prompt_block(whitelist)}

Safe vocabulary (every word here has been verified):
{vocab_list}

VOCABULARY NOVELTY: avoid reusing content words from the last 5 passages.
{novelty_block}

EXEMPT — repetition is desired, reuse freely: all pinned lines, every required
word above, every word from a previous take of THIS scene, and every word on
this list:
{exempt_block}

Grammar hint (include naturally if it fits — never force it):
{desc}
{context_block}
Output ONLY the script."""

    msg = script_message(
        model=MODEL_HARD,
        max_tokens=8000,
        system=system,
        messages=[{"role": "user", "content": "Write the script."}],
    )
    return msg.content[0].text.strip()


# ── Who is allowed to say what ─────────────────────────────────────────────────
# Ep. 12 had シャヤ：ご試着なさいますか — 尊敬語 aimed at a customer, in the customer's
# own mouth. The proofreader is asked to check honorific direction and missed it, so
# Python checks the unmistakable cases: service formulas and 尊敬語 forms that only
# staff address to a customer. Not a style opinion — a customer saying いらっしゃいませ
# or asking ご〜なさいますか about himself is simply the wrong speaker.
STAFF_ONLY = [
    r"いらっしゃいませ", r"かしこまりました", r"少々お待ちください", r"お待たせしました",
    r"承知(いた)?しました", r"恐れ入りま", r"申し訳ございません", r"さようでございます",
    r"ご?[^\s。、]{1,6}なさいま",            # ご試着なさいますか / どうなさいますか
    r"お[^\s。、]{1,6}でございます", r"でございます", r"ございます(?<!ありがとうございます)",
    r"お[^\s。、]{1,5}ですか(?=[^\w]|$)",   # お探しですか / お決まりですか
    r"いたします", r"承ります",
]
_STAFF_OK_IN_CUSTOMER = re.compile(r"ありがとうございます|おはようございます|ごちそうさま")


def role_violations(text):
    """[(line, phrase)] for シャヤ lines that use staff-only language."""
    out = []
    for line in (text or "").split("\n"):
        m = SPEAKER_LABEL_RE.match(line)
        if not m or SHAYA["name"] not in m.group(0):
            continue
        body = _STAFF_OK_IN_CUSTOMER.sub("", line[m.end():])
        for pat in STAFF_ONLY:
            hit = re.search(pat, body)
            if hit:
                out.append((line.strip(), hit.group(0)))
                break
    return out


def repair_roles(text, violations, episode, known_set, whitelist):
    """Give the line back to whoever should be saying it."""
    pinned = pinned_lines_for(episode, whitelist)
    listing = "\n".join(f"- {line}   ← {phrase} is staff language" for line, phrase in violations)
    system = f"""Every kanji you write must be one of these; anything else must be kana:
{kanji_string(known_set)}

In this script シャヤ is the CUSTOMER. These lines put staff language in his mouth:
{listing}

Fix each one. Either the line belongs to the staff member (move it, keeping the
exchange sensible), or シャヤ should say the customer's version of it
(ご試着なさいますか → 試着してもいいですか; お待たせしました → お待たせしました is staff only,
a customer says すみません, お待たせして…). Staff keep 尊敬語 for the customer's actions and
謙譲語 for their own; the customer uses plain です/ます.

Change nothing else: same speakers elsewhere, same number of turns, same situation,
and these lines verbatim:
{chr(10).join('- ' + p for p in pinned)}

Output ONLY the revised script."""
    msg = script_message(
        model=MODEL_HARD, max_tokens=8000, system=system,
        messages=[{"role": "user", "content": text}],
    )
    return msg.content[0].text.strip()


class TruncatedScript(RuntimeError):
    """The model hit its output limit mid-script."""


def script_message(**kwargs):
    """Every call that returns a WHOLE script goes through here.

    Ep. 12 ended on 店員：似た柄。 — a line cut off mid-sentence — because only the
    annotator checked `stop_reason`; a rewrite that ran out of output tokens was
    used as if it were complete, and terminate_lines then put a 。 on the stump.
    Truncation is a hard failure: the caller discards the candidate."""
    msg = client.messages.create(**kwargs)
    if msg.stop_reason == "max_tokens":
        raise TruncatedScript(f"hit max_tokens ({kwargs.get('max_tokens')})")
    return msg


def looks_truncated(text):
    """Secondary check for a cut-off that `stop_reason` missed: a last line that is
    both unterminated AND a stub (店員：似た柄).

    Deliberately conservative — pinned staff lines legitimately arrive without a
    terminator (何名様ですか), and terminate_lines adds those later. Only the
    combination of "no 。！？" and "barely any content" means cut off."""
    lines = [l.strip() for l in (text or "").strip().split("\n") if l.strip()]
    if not lines:
        return False
    last = lines[-1]
    if last[-1] in "」』）)。！？…":     # closed quote or real terminator — finished
        return False
    body = SPEAKER_LABEL_RE.sub("", last)      # drop "店員：" before measuring
    return len(body) < 5                       # 似た柄 = 3; 何名様ですか = 6, legitimate


def repair_text(text, violations, known_set, accumulated_forbidden, pinned=None):
    """Fix forbidden kanji without disturbing anything else.

    `pinned` must be passed wherever an episode's staff lines are in play: left to
    itself this call rewrites whole sentences and will quietly drop a pinned line,
    which then invalidates the repair it was invoked to rescue."""
    forbidden_str = "".join(sorted(accumulated_forbidden))
    violations_text = format_violations(text, violations)
    pinned_block = ""
    if pinned:
        pinned_block = "\n\nNEVER change, paraphrase, reorder or remove these lines. They must appear\nin your output verbatim, character for character:\n" + "\n".join(pinned)

    system = f"""You are fixing a Japanese passage that used forbidden kanji.

FORBIDDEN kanji (must not appear anywhere in your output):
{forbidden_str}

These kanji are not known by the learner. Do not use them, and do not write them in kana either — change what the sentence describes entirely.

Approved kanji (everything else is either kana or one of these):
{kanji_string(known_set)}{pinned_block}"""

    user = f"""Passage:
{text}

Violations to fix:
{violations_text}

Rewrite the entire passage. Fix only the violating sentences; keep all clean sentences identical.
Output ONLY the corrected Japanese text."""

    msg = client.messages.create(
        model=MODEL_HARD,
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return msg.content[0].text.strip()


def kana_fallback(text, violations):
    """
    Last-resort: rewrite each violating word as kana (hiragana for native words,
    katakana for loanwords), preserving conjugation. Leave the rest of the text
    untouched. Used only after the repair loop is exhausted.
    """
    items = "\n".join(f"- {v['word']}  (unknown kanji: {' '.join(v['unknown_kanji'])})" for v in violations)
    system = """You are converting specific Japanese words from kanji to kana,
preserving conjugation. Output the corrected passage and nothing else.

Rules:
- For each listed word, replace it with its hiragana reading (or katakana for loanwords).
- Preserve conjugation exactly. e.g. 乗り込んだ → のりこんだ, 座った → すわった, 腰を下ろす → こしをおろす.
- Do NOT change any other word in the passage.
- Do NOT add or remove sentences.
- Output the full passage with those substitutions made."""
    user = f"""Words to convert to kana (only these):
{items}

Passage:
{text}"""
    msg = client.messages.create(
        model=MODEL_HARD,
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return msg.content[0].text.strip()


def proofread_text(text, episode=None, whitelist=None):
    """
    Opus reviews every line for grammar and completeness, and (when an episode is
    supplied) that the script did its job: pinned lines verbatim, every customer
    function attempted, turn count met, spoken-language feature minimums met.

    The proofreader does NOT judge kanji. It cannot see the approved set and must
    never rewrite kanji to kana — it guesses wrong (it once kana-ified 大丈夫 on
    the grounds that 丈 was out of set; 丈 is RTK #1). Kanji is the Python
    validator's job, in phases 4 and 6, and run() re-validates after this pass.

    Returns (corrected_text, was_changed, notes).
    """
    whitelist = whitelist or {}
    script_block = ""
    if episode:
        pinned = pinned_lines_for(episode, whitelist)
        pinned_block = "\n".join(pinned) if pinned else "(none)"
        functions_block = "\n".join(f"- {f}" for f in episode["customer_functions"])
        speaker_lines = "\n".join(f"- {sp['name']} — {sp['register']}" for sp in episode["speakers"])
        script_block = f"""

SCRIPT REQUIREMENTS — check these too, and FIX the script if any fails:
0. FORMAT — apart from one optional stage-direction line at the very top, EVERY
   non-blank line must begin with a speaker label and a colon. If a line lost its
   label, work out who says it and put the label back.
5. PINNED LINES — every one of these must appear verbatim, character for character.
   If one is missing or paraphrased, restore it exactly:
{pinned_block}
6. CUSTOMER FUNCTIONS — シャヤ must attempt each of these somewhere in the script.
   If one is missing, add a turn for it:
{functions_block}
7. TURN COUNT — at least {episode["target_turns"]} turns (speaker-labelled lines).
   If short, extend the exchange naturally rather than padding one line.
8. REGISTER — each speaker keeps their assigned level throughout:
{speaker_lines}
   Do not flatten staff 敬語 into plain です/ます, and do not make シャヤ fluent.
   ね and よ are NOT errors. ね on a polite or 敬語 predicate
   (かしこまりましたね / カードでございますね) is correct service speech — leave it.
9. SPOKEN-LANGUAGE MINIMUMS — count them. If any is short, ADD turns to reach it:
   - backchannels (相槌: はい / ええ / そうですね / なるほど / うん / へえ): at least 4
   - fillers (えっと / あの / まあ / なんか / ちょっと), mostly on シャヤ: at least 3
   - trailing setups (言いさし: 〜んですけど… / 〜んですが… / ちょっと…): at least 1
   - echo confirmations (one speaker repeating the other's words back): at least 2
   - self-repair (あ、じゃなくて… / えっと、違います): at least 1
10. シャヤ IS NOT FLUENT — at least TWO non-fluent strategies from him:
   asking for repetition or slower speech, confirming his understanding
   (〜ということですか / 〜でいいですか), admitting a gap (わかりません), or
   describing a word he doesn't know instead of naming it.
11. HONORIFIC DIRECTION — staff use 尊敬語 for the CUSTOMER's actions
   (お決まりですか / ご利用になりますか / お持ちですか) and 謙譲語 for THEIR OWN
   (お持ちします / いたします / かしこまりました). Never reversed. Fix any staff line that
   applies 尊敬語 to the staff's own action."""

    system = f"""You are a Japanese grammar expert reviewing a short scene script written for a language learner.

Your job: ensure every line is correct before a student reads it. Incorrect Japanese is worse than no Japanese.

Preserve the script format exactly — speaker label, colon, line, one line per turn.

Check each line for ALL of the following:
1. GRAMMATICALLY COMPLETE — every sentence must have a main predicate (a verb or copula that closes the sentence). A noun phrase with no verb (e.g. 「パスポートを見せて進んだ職員」) is NOT a sentence — it is a fragment. Fix it.
2. GRAMMATICALLY NATURAL — correct particles, natural word order, no awkward constructions a native speaker would not say. Natural SPOKEN Japanese: hesitation, fragments and trailing clauses are correct here, not errors.
3. SEMANTICALLY COHERENT — the sentence makes sense and the subject/object relationships are clear. An answer must not appear before the question it answers.
4. SUBJECT CLARITY — if a dropped subject (∅が) would cause genuine ambiguity about who is doing what, restructure to clarify.

DO NOT JUDGE KANJI. You cannot see the learner's approved kanji set, so you have no
basis for deciding whether a character is allowed. Never convert kanji to kana, and
never change a word because you suspect its kanji is too advanced. A separate
validator handles that. Leave every word spelled exactly as you found it unless it
is grammatically wrong.
{script_block}

Output format — STRICT:
- First line of output must be the start of the corrected passage. No preamble, no analysis, no "Checking each sentence" notes.
- After the full corrected passage, a blank line, then "NOTES:" followed by a one-sentence summary (or "NOTES: ok" if unchanged).
- Do NOT include any commentary, reasoning, or per-sentence breakdown before the passage."""

    msg = script_message(
        model=MODEL_PROOFREAD,
        max_tokens=8000,
        system=system,
        messages=[{"role": "user", "content": f"Passage to review:\n{text}"}],
    )
    response = msg.content[0].text.strip()

    # Split passage from notes
    if "NOTES:" in response:
        parts = response.split("NOTES:", 1)
        corrected = parts[0].strip()
        notes = parts[1].strip()
    else:
        corrected = response.strip()
        notes = ""

    # Sanity check: if corrected is empty or wildly different length, keep original
    if not corrected or len(corrected) < len(text) * 0.3:
        return text, False, "proofread returned unusable output — kept original"

    was_changed = corrected != text
    return corrected, was_changed, notes


# ── Spoken-feature verification (phase 7) ──────────────────────────────────────
# Opus is unreliable at counting its own output, so the minimums are checked in
# Python and shortfalls are sent back as a targeted repair naming exactly what is
# missing and how many more are needed.

_BACKCHANNEL = ["はいはい", "うんうん", "そうですね", "なるほど", "はい", "ええ",
                "うん", "へえ", "ふーん", "あー", "ああ"]
_FILLER      = ["えっと", "ええと", "あの", "まあ", "なんか", "ちょっと", "そうですね"]
_TRAILING    = ["んですけど", "んですが", "んだけど", "のですが", "ですけど…", "ちょっと…"]
_SELF_REPAIR = ["じゃなくて", "ではなくて", "違います", "ちがいます", "違った", "ちがった",
                "あ、すみません", "あ、ちがう", "あ、違う"]
_NON_FLUENT  = ["もう一度", "もういちど", "ゆっくり", "聞き取れ", "ききとれ",
                "ということですか", "ってことですか", "でいいですか", "でよろしいですか",
                "つまり", "わかりません", "わからない", "上手じゃなく", "じょうずじゃなく",
                "何と言いますか", "なんと言いますか", "何ていう", "なんていう", "意味ですか"]

# Function words that don't count as an echo when repeated.
_ECHO_STOP = {"ですか", "ですね", "ます", "ました", "ません", "はい", "ござい", "ください",
              "でござ", "そうです", "よろしい", "おねがい", "お願い", "ありがと"}

SPOKEN_MINIMUMS = {
    "backchannels": 4,
    "fillers": 3,
    "trailing_setups": 1,
    "echo_confirmations": 2,
    "self_repair": 1,
    "non_fluent": 2,
}


def script_turns(text):
    """[(speaker, body)] for each speaker-labelled line."""
    out = []
    for line in text.split("\n"):
        m = re.match(r'^\s*([^\s:：]{1,12})\s*[:：]\s*(.*)$', line)
        if m and m.group(2).strip():
            out.append((m.group(1), m.group(2).strip()))
    return out


# Single kanji that are too common to count as an echo when repeated.
_ECHO_COMMON_KANJI = set("何一二三四五六七八九十人日時本方事物上下中前後今")


def _content_chunks(body):
    """Content words worth calling an echo. Single kanji count — 水 / 魚 / 席 are
    real echoes — minus the high-frequency ones that would fire on everything."""
    chunks = []
    for m in re.finditer(r'[一-鿿]{1,10}|[ァ-ヿ]{2,10}|[ぁ-ゟ]{3,10}', body):
        c = m.group()
        if len(c) == 1 and c in _ECHO_COMMON_KANJI:
            continue
        if c in _ECHO_STOP or any(c.startswith(s) for s in _ECHO_STOP):
            continue
        chunks.append(c)
    return chunks


def spoken_feature_report(text, learner="シャヤ"):
    """Count the spoken-language features. Returns {feature: count}."""
    turns = script_turns(text)
    learner_bodies = [b for sp, b in turns if sp == learner]

    backchannels = sum(
        1 for _, b in turns if any(b.startswith(w) for w in _BACKCHANNEL))
    fillers = sum(b.count(w) for b in learner_bodies for w in _FILLER)
    trailing = sum(b.count(w) for _, b in turns for w in _TRAILING)
    repair = sum(b.count(w) for b in learner_bodies for w in _SELF_REPAIR)
    non_fluent = sum(1 for w in _NON_FLUENT if any(w in b for b in learner_bodies))

    echoes = 0
    for i in range(1, len(turns)):
        prev_sp, prev_b = turns[i - 1]
        sp, b = turns[i]
        if sp == prev_sp:
            continue
        if any(c in b for c in _content_chunks(prev_b)):
            echoes += 1

    return {
        "backchannels": backchannels,
        "fillers": fillers,
        "trailing_setups": trailing,
        "echo_confirmations": echoes,
        "self_repair": repair,
        "non_fluent": non_fluent,
    }


def spoken_feature_shortfalls(text):
    """{feature: (got, needed)} for everything below its minimum."""
    counts = spoken_feature_report(text)
    return {k: (counts[k], v) for k, v in SPOKEN_MINIMUMS.items() if counts[k] < v}


_SHORTFALL_HINTS = {
    "backchannels": "short 相槌 turns of their own — はい / ええ / そうですね / なるほど "
                    "(casual: うん / へえ / ふーん). Give the listener their own turn.",
    "fillers": "fillers on シャヤ's lines — えっと / あの / まあ / なんか / ちょっと.",
    "trailing_setups": "an unfinished 言いさし setup — 「すみません、予約してるんですけど…」 / "
                       "「ちょっとおききしたいんですが…」.",
    "echo_confirmations": "echo confirmation — one speaker repeating the other's words back "
                          "(店員「二名様ですね」→ シャヤ「はい、二名です」).",
    "self_repair": "self-repair from シャヤ — 「あ、じゃなくて…」 / 「えっと、違います」.",
    "non_fluent": "non-fluent strategies from シャヤ — asking for repetition "
                  "(もう一度お願いします), confirming understanding (〜ということですか), "
                  "or admitting a gap (すみません、わかりません).",
}


def repair_spoken_features(text, episode, shortfalls, whitelist, known_set):
    """Add the missing spoken-language features without touching pinned lines.

    This is a GENERATION call, so unlike the proofreader it carries the kanji rule —
    otherwise every repair introduced a fresh unknown kanji and got thrown away,
    leaving the shortfall in place."""
    wanted = "\n".join(
        f"- {k.replace('_', ' ')}: you have {got}, need at least {need} — add {need - got} more "
        f"{_SHORTFALL_HINTS[k]}"
        for k, (got, need) in shortfalls.items())
    pinned = pinned_lines_for(episode, whitelist)
    pinned_block = "\n".join(pinned) if pinned else "(none)"

    system = f"""You are revising a Japanese scene script so it sounds like real speech.

The script below is grammatically fine but is missing required spoken-language features.

ADD exactly what is listed. Add new short turns where needed — do not pad existing
lines into paragraphs. Keep the script format: speaker label, colon, line, one line
per turn.

MISSING:
{wanted}

DO NOT:
- change or paraphrase any of these pinned lines, which must stay verbatim:
{pinned_block}
- change any word's spelling. Words written in kana stay in kana; words written in
  kanji stay in kanji. You are adding turns, not respelling anything.
- remove any existing turn.

KANJI RULE for anything you ADD — every kanji in a new line must be one of these:
{kanji_string(known_set)}

If a word you want needs a kanji outside that list, write the whole line differently
or use a kana-only word. Kana-only words and katakana are always safe.

Output ONLY the revised script."""

    msg = script_message(
        model=MODEL_HARD,
        max_tokens=8000,
        system=system,
        messages=[{"role": "user", "content": text}],
    )
    return msg.content[0].text.strip()


# ── Vocabulary novelty ─────────────────────────────────────────────────────────
# New words per passage fell from ~50 to 19 because novelty was only a request in
# the prompt ("avoid reusing content words from the last 5 passages") with nothing
# counting the result — the same mistake the spoken-feature minimums used to make.
# Python counts it and a targeted repair fixes a short draft.
# Targets are in extract_lemmas units, which run ~70% of the annotated lemma count
# (measured over Eps. 9-11: 11/19, 16/21, 14/19). 18 ≈ 26 annotated new words —
# against the 19 Ep. 11 actually had.
NOVELTY_TARGET = 18              # first read of a scene
NOVELTY_TARGET_VARIATION = 8     # a re-run is supposed to reuse its scene's words
_NOVELTY_SKIP_POS = {"particle", "auxiliary", "punctuation", "other"}


def lemmas_of(tokens):
    out = set()
    for tok in tokens:
        word = (tok.get("base") or tok.get("surface") or "").strip()
        if word and tok.get("pos", "") not in _NOVELTY_SKIP_POS and len(word) > 1:
            out.add(word)
    return out


def extract_lemmas(text):
    """Dictionary forms of the content words in a draft — a small, fast call.

    The novelty gate runs BEFORE annotation: annotating a 39-line script takes ~6
    minutes, and re-annotating after every repair would push a generation past 20.
    This is only used for counting, so approximate lemmas are fine; the passage is
    annotated once, at the end, as before."""
    msg = client.messages.create(
        model=MODEL, max_tokens=4000,
        system=("Work through this Japanese text line by line and list the dictionary form of "
                "EVERY content word: nouns, verbs, adjectives, adverbs, counters, katakana words, "
                "and the noun inside polite forms (お飲み物 → 飲み物). Completeness matters more "
                "than brevity — a short list is wrong. Each word once, one per line, Japanese only. "
                "Skip particles, auxiliaries (です/ます/ている), punctuation, speaker labels and "
                "personal names. No numbering, no English, no commentary."),
        messages=[{"role": "user", "content": text}],
    )
    return {w.strip() for w in msg.content[0].text.splitlines()
            if len(w.strip()) > 1 and not re.search(r"[A-Za-z]", w)}


def novelty_report(tokens, seen_lemmas):
    """(new lemmas in this passage, lemmas it reuses) against everything read so far."""
    lemmas = lemmas_of(tokens)
    return sorted(lemmas - set(seen_lemmas)), sorted(lemmas & set(seen_lemmas))


def repair_novelty(text, episode, need, reused, candidates, known_set, whitelist):
    """Ask for `need` more unseen content words, naming what to swap out and what
    the scene's vocabulary pool offers. A generation call, so it carries the approved
    kanji list; pinned lines and turn count must survive."""
    pinned = pinned_lines_for(episode, whitelist)
    pool = "、".join(sorted(candidates)[:60]) if candidates else "(use your own, scene-appropriate)"
    system = f"""Every kanji you write must be one of these. Anything else must be kana,
or the sentence must be changed so the word isn't needed:
{kanji_string(known_set)}

This script is correct but says almost nothing the learner has not already read in
earlier passages. Revise it so it introduces at least {need} MORE content words that
do not appear in this list of words he has already met:
{"、".join(reused[:80])}

How to do it:
- Keep every pinned line below EXACTLY as written, keep the same speakers, the same
  number of turns, and the same situation.
- Swap repeated generic wording for specific, scene-appropriate words: the objects
  involved, what they are like, what is done with them. Add a concrete detail to a
  line rather than lengthening the script.
- Natural service Japanese only. Formulas (いらっしゃいませ, かしこまりました,
  お願いします) stay — they are supposed to repeat.
- Pick words you can WRITE with the approved kanji above (or in kana). The obvious
  choices are often just out of reach — 生ビール, 海藻サラダ, 焼きたて, 煮物, 鮮魚 all
  use kanji this learner does not have. Prefer the list below, or kana/katakana words.

Vocabulary that is safe for this learner and fits the scene — prefer these:
{pool}

PINNED LINES (verbatim):
{chr(10).join('- ' + p for p in pinned)}

Output ONLY the revised script."""
    msg = script_message(
        model=MODEL_HARD, max_tokens=8000, system=system,
        messages=[{"role": "user", "content": text}],
    )
    return msg.content[0].text.strip()


def speakers_from_labels(raw_text):
    """'shaya' | 'other' per sentence, read straight off the script's speaker labels.

    Requires terminate_lines() to have run, so every sentence sits on one line;
    the stage direction (no label) takes Shaya's voice, like narration did."""
    labels = []
    for line in raw_text.split('\n'):
        m = SPEAKER_LABEL_RE.match(line)
        who = 'other' if m and SHAYA["name"] not in m.group(0) else 'shaya'
        labels += [who] * len(split_sentences(line))
    return labels


def attribute_speakers(raw_text):
    """Label each sentence 'shaya' or 'other' for TTS voice selection."""
    sentences = split_sentences(raw_text)
    if not sentences:
        return []
    # Scripts carry explicit labels — no model call, and no way to misalign.
    if SPEAKER_LABEL_RE.search(raw_text):
        return speakers_from_labels(raw_text)

    system = """Label each sentence for text-to-speech voice selection.

The narrator/protagonist is Shaya (シャヤ), a young American man. Other characters are people he meets.

Rules:
- 'shaya' = narration OR dialogue Shaya himself speaks
- 'other' = dialogue spoken by another character (staff, strangers, etc.)

Look for 「」 quotation marks and context to determine speaker. Narration lines are always 'shaya'.

Output one label per line (just the word 'shaya' or 'other'), in sentence order. Nothing else."""

    numbered = "\n".join(f"{i+1}. {s}" for i, s in enumerate(sentences))
    msg = client.messages.create(
        model=MODEL,
        max_tokens=256,
        system=system,
        messages=[{"role": "user", "content": numbered}],
    )
    labels = []
    for line in msg.content[0].text.strip().splitlines():
        line = re.sub(r'^\d+[.)]\s*', '', line.strip()).lower()
        labels.append('other' if 'other' in line else 'shaya')
    while len(labels) < len(sentences):
        labels.append('shaya')
    return labels[:len(sentences)]


BREAKDOWN_SYSTEM = """You are explaining a Japanese sentence to an English speaker learning with Cure Dolly's method.

Give a full structural breakdown in three parts:

**STRUCTURE** — one line showing the skeleton: who does what, in the form [∅が / Xは] [Y を/に] [verb-chain]. Mark dropped subjects as ∅が.

**HOW IT WORKS** — walk through the sentence left to right. Sentence-final particles
(ね よ よね っけ な の) are structural elements and must be explained, not skipped —
say what each contributes and, for ね, what shared understanding is being checked. For each piece: what it IS structurally, why it is allowed to attach to what came before, and what it contributes. Explain the chain of inflections as structural decisions — don't just label them, explain the mechanism. Use **bold** for the Japanese word being discussed. Reference the actual words throughout.

**PLAIN ENGLISH** — one natural English translation.

Be precise. Be specific to this sentence only. Do not give general grammar lessons."""


def generate_breakdowns(raw_text, tokens):
    # Group tokens into sentences by punctuation TOKENS — guarantees the
    # sentence text we send to Claude matches the tokens we send alongside it.
    # (Character-counting against raw_text drifts when raw_text has whitespace
    # not represented as tokens.)
    groups = group_tokens_into_sentences(tokens, raw_text=raw_text)
    return [breakdown_for_group(group) for group in groups]


def breakdown_for_group(group):
    sentence = ''.join(t.get('surface', '') for t in group)
    token_summary = ', '.join(f"{t['surface']} ({t.get('pos','')})" for t in group)
    msg = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=BREAKDOWN_SYSTEM,
        messages=[{"role": "user", "content": f"Sentence: {sentence}\nTokens: {token_summary}"}],
    )
    return msg.content[0].text.strip()


def next_passage_number(conn):
    """Passages are numbered in the order they are READ, not by their position in
    the itinerary. The scheduler interleaves settings, so arc order skips around
    (Ep. 11 izakaya → Ep. 14 shopping) and skipped numbers are just confusing."""
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM passages")
        return cur.fetchone()[0] + 1


def generate_title(number, slug, profile="A"):
    # e.g. "Ep. 12 — Secondhand Clothes" / "Ep. 12 — Hotel Checkin (take B)"
    label = slug.replace("_", " ").replace("-", " ").title()
    suffix = "" if profile == "A" else f" (take {profile})"
    return f"Ep. {number} — {label}{suffix}"


def annotate_text(text, extra_rules="", context=None):
    # extra_rules / context: lib/media annotates a show's subtitles in chunks, with
    # rules for casual speech and dialect, and the surrounding lines as context.
    system = f"""Analyze each token in this Japanese text and return a JSON array.

Full text for context: {context or text}

TOKENIZATION RULES — important:
- The text is a script: lines begin with a speaker label ("店員：", "シャヤ："). Labels are NOT part of the text — never emit a token for a label or its colon. Start each line's tokens at the first word after the colon.
- Quote characters 「 」 『 』 must ALWAYS be standalone tokens. Never merge them with the words they surround. e.g. 「もうすぐ着く」 → ["「", "もうすぐ", "着く", "」"], not a single "「もうすぐ着く」" token.
- Other punctuation (。、!?…—) likewise gets its own token.
- Each verb/adverb/noun is its own token, even inside dialogue.
- Particles (は が を に へ で と も から まで や か ね よ etc.) are ALWAYS their own standalone tokens. Never merge a particle into a surrounding noun or verb, even in fixed/idiomatic phrases like 手に取る, 気にする, 目にする, 役に立つ. Split 手に取って → ["手","に","取って"], not ["手に取って"]. The particle's grammatical role (marking direction, target, location, etc.) must be visible as a separate token for the structural breakdown to work.
- Mimetic words (giongo/gitaigo — kana reduplications like キラキラ, ドキドキ, フワフワ, ピカピカ, ガタガタ, ワクワク, ぼんやり, etc.) used with する: keep the full form as ONE surface token (e.g. surface "キラキラする"), but set `base` to JUST the mimetic ("キラキラ"), `base_reading` to the mimetic's kana, and `base_definition` to the mimetic's standalone meaning (e.g. "(mimetic) sparkling, glittering — combine with する to verbalize"). The mimetic is the lexical entry; する is an attached auxiliary. This is different from kanji-noun + する compounds (勉強する, 散歩する), where base should remain the full する form.

For each token return:
  "surface"      — text as written
  "base"         — dictionary form. For na-adjectives, give the BARE stem WITHOUT the copula だ (e.g. base "ほのか" not "ほのかだ", "静か" not "静かだ") — the na-adj stem appears independently in real usage, so だ is a separable copula. BUT auxiliary constructions (ようだ, hearsay そうだ) are the OPPOSITE: keep the full unit with だ (base "ようだ" not "よう", and ように → base "ようだ") — they never appear as a bare stem. Exception: みたい is its own headword (base "みたい", never "みたいだ"). (Genuine だ-final words like からだ, あいだ also keep their だ.)
  "reading"      — hiragana reading of surface form
  "pos"          — noun | verb | i-adj | na-adj | adverb | particle | auxiliary | conjunction | other
  "definition"      — the meaning of this token AS IT APPEARS in this sentence (contextual gloss — e.g. "while holding" for 持ちながら). Used for grammar notes.
  "base_definition" — dictionary definition of the BASE form, always uninflected (e.g. "to hold; to carry" for 持つ). Used on review cards. For uninflected words where surface == base, same as definition.
  "base_reading"    — hiragana reading of the BASE form (e.g. "もつ" for 持つ, NOT "もちながら"). For uninflected words where surface == base, same as reading.
  "pitch_accent" — standard Tokyo-dialect accent as an integer (0=heiban, 1=atamadaka, n=drops after nth mora), counting in MORA (ゃゅょ/small vowels fuse; long vowels, っ, ん each count as a mora). For any word (noun/verb/adj/adverb/mimetic) ALWAYS give an integer — NEVER null. If accent is variable or uncertain, give the most common standard reading (use 0 only if genuinely heiban). null is allowed ONLY for non-lexical tokens (bare particles, punctuation).
  "steps"        — for inflected/compound verb forms ONLY (see rules below)
  "concept_tag"  — string or null (e.g. te-iru-resultant, te-iku, te-kuru, nagara, tai, temo, tara)
  "grammar_note" — see rules below

═══ LEXICAL FORM RULES (base / pos / definition / pitch) ═══
AUXILIARY CONSTRUCTIONS: ようだ、そうだ (hearsay)、らしい — store the full
construction as `base`, never strip to a bare stem; みたい is the headword "みたい"
(no だ). base "ようだ" not "よう" (ように too → "ようだ"); よう
alone means nothing to a learner. pos = "auxiliary". These always appear with their
grammatical tail (ようだ/ような/ように), so the recognizable unit is the headword.

NA-ADJECTIVE STEMS: store the bare stem WITHOUT だ (base "ほのか" not "ほのかだ";
"静か" not "静かだ"). pos MUST be "na-adj", never "adverb" — the に form (ほのかに) is
the adverbial inflection of the stem, not a separate adverb entry, and the な form
(静かな) is the attributive. base_reading is the bare stem's reading.

VERB BASE = THE PLAIN DICTIONARY VERB: potential, passive, causative, causative-
passive, たい, negative, polite and every other inflection reduce to the verb it was
built from — 食べられる → 食べる, 行かせる → 行く, 読める (can read) → 読む. Those are
the steps, never the base. Transitive/intransitive PARTNERS are different: 近づける
(to bring X near) and 近づく (to approach), 開ける/開く, 出す/出る are separate
dictionary verbs — base is the one actually used, and its definition is its own
meaning ("to bring close; to hold near"), never "causative of …" / "form of …".
Name the partner in grammar_note ("transitive partner of 近づく — someone moves
something closer"). Decide by the sentence: 近づけると with an object being moved is
近づける; "can get close" is the potential of 近づく → base 近づく.

MEANINGS: never write meanings as English infinitives for non-verbs. Auxiliaries,
adjectives and nouns get present-tense / nominal English glosses: "seems like;
appears to be" NOT "to seem like"; "quiet; calm" NOT "to be quiet". Only true verbs
use the "to X" infinitive gloss.

PITCH: always an integer for every content word AND auxiliary — never null. If
uncertain, use the most common Tokyo-standard reading (0 only if genuinely heiban).

═══ STEPS — structural chain rules ═══
Each step must explain THREE things:
  1. What this form IS structurally (not just its name)
  2. Why it is ALLOWED to attach to what came before
  3. What it CONTRIBUTES to the chain — what new meaning/property it adds

Each step object MUST include all four fields: "from", "to", "rule", "detail".
- "from": the form at the start of this step (e.g. "歩く")
- "to": the form at the end of this step (e.g. "歩いて")
- "rule": short name of the rule (e.g. "te-form")
- "detail": full structural explanation (see below)

Bad step: {{"from": "歩く", "to": "歩いて", "rule": "te-form", "detail": "connects verb to next element"}}
Good step: {{"from": "歩く", "to": "歩いて", "rule": "te-form", "detail": "て puts 歩く into its conjunctive (connector) state — a suspended, incomplete form that hands the verb off to whatever follows. It doesn't mean 'and then'; it means the action is held open. This open state is what allows auxiliaries like いく, くる, みる, もらう, いる to attach."}}

Bad step: {{"from": "歩いて", "to": "歩いていく", "rule": "ていく", "detail": "action moves away"}}
Good step: {{"from": "歩いて", "to": "歩いていく", "rule": "て + いく (directional auxiliary)", "detail": "いく (to go) attaches to the open て-form and acts as an auxiliary — it contributes the directionality of the action: movement AWAY from the current reference point in time or space. 歩いていく = the walking is going-away-ward, moving outward from where we are now."}}

Bad step: {{"from": "たずねて", "to": "たずねてみる", "rule": "てみる", "detail": "try doing"}}
Good step: {{"from": "たずねて", "to": "たずねてみる", "rule": "て + みる (try auxiliary)", "detail": "みる (to see/look) attaches to the suspended て-form of たずねる. As an auxiliary, みる contributes 'try X to see what happens' — the seeing is metaphorical: do the action and observe the result. The te-form is required because auxiliaries always attach to the conjunctive open state."}}

Bad step: {{"from": "みて", "to": "みよう", "rule": "volitional", "detail": "expresses intention"}}
Good step: {{"from": "みる", "to": "みよう", "rule": "volitional よう", "detail": "よう transforms the verb into the speaker's volitional — their will or intention directed at themselves ('let's', 'I'll'). It attaches to the masu-stem of みる (み → みよう). Combined with the てみる chain, the whole thing = 'let's try [asking]' — the volitional scopes over the entire compound."}}

═══ GRAMMAR_NOTE rules ═══
Required for: particles, auxiliaries, all inflected endings, any grammar construction
Optional for: plain uninflected nouns (skip unless non-obvious)

The note must explain the structural role in THIS sentence, not a dictionary definition.
Reference the actual words. Explain WHY the structure works, not just what it produces.

Particle notes:
- は: name what は sets as topic; explain it sits OUTSIDE the logical subject-object-verb engine; name what ∅が (dropped subject) is
- が: name exactly what が marks as the true grammatical subject
- を: state whether OBJECT or PATH TRAVERSAL; explain with the actual noun
- に: explain which role に is playing (location of existence, destination, recipient, time, etc.) with the actual noun
- まで: explain the endpoint or limit it marks, with the actual content
- も: in ても construction, explain that も attaches to the conjunctive て-form and contributes 'even' — the whole ても = 'even if/even having done X'
- と: state whether quotation marker, 'and', or conditional 'whenever'
- ね: SENTENCE-FINAL CONFIRMATION. Name what shared understanding is being checked in
  THIS sentence. ね is NOT casual — it attaches to whatever predicate precedes it and
  inherits that predicate's politeness (帰るね plain / 帰りますね polite /
  でございますね 敬語), so never describe it as informal. Say what the speaker is
  inviting the listener to confirm.
- よ: SENTENCE-FINAL ASSERTION. The speaker is telling the listener something they do
  not already know. Contrast with ね. よね = よ + ね: assert, then invite confirmation.
- っけ: half-remembered fact — the speaker is retrieving something they should already
  know and checking it (何時からだっけ). Attaches to plain form or でした.
- な / の (sentence-final): explain which — な as self-directed musing or soft
  assertion, の as explanatory/questioning nominalizer

Auxiliary/ending notes:
- ている: state ONGOING ACTION or RESULTANT STATE; explain why for THIS verb in THIS sentence
- ていく: explain the away-from-now directionality with the actual action
- てくる: explain the toward-now / arriving directionality with the actual action
- てみる: explain the 'try to see' metaphor with the actual action being tried
- てもらう/てくれる/てあげる: explain the giving/receiving direction relative to speaker
- たら/ば/と/なら: explain the specific condition and what follows from it, with actual sentence content
- ∅が: whenever subject is dropped, name what it is (usually speaker)
- Volitional: explain who the will is directed at and what action it scopes over
{extra_rules}
Skip punctuation tokens. Return ONLY a valid JSON array."""

    chunks = []
    stop_reason = None
    with client.messages.stream(
        model=MODEL,
        max_tokens=64000,
        system=system,
        messages=[{"role": "user", "content": f"Annotate this text:\n{text}"}],
    ) as stream:
        for text_chunk in stream.text_stream:
            chunks.append(text_chunk)
        final = stream.get_final_message()
        stop_reason = final.stop_reason
    raw = "".join(chunks).strip()
    raw = re.sub(r'^```(?:json)?\s*', '', raw)
    raw = re.sub(r'\s*```$', '', raw)
    if stop_reason == "max_tokens":
        raise RuntimeError(f"Annotation hit max_tokens ({len(raw)} chars). Passage may be too long; raise max_tokens or split.")
    return json.loads(raw)


def extract_grammar_tags(tokens):
    counts = {}
    for tok in tokens:
        tag = tok.get("concept_tag")
        if tag:
            counts[tag] = counts.get(tag, 0) + 1
    return counts


# ── Main pipeline ──────────────────────────────────────────────────────────────

_stage_cb = None  # optional: set by API to receive progress updates

def _emit(stage):
    if _stage_cb:
        try: _stage_cb(stage)
        except Exception: pass


def run(episode=None, dry_run=False, profile=None):
    conn = get_conn()
    known_set = load_known_kanji(conn)
    recent_tags = load_recent_grammar_tags(conn)
    prev_passages = load_recent_passages(conn, n=3)
    recent_surfaces = load_recent_vocab_surfaces(conn, n=5)
    seen_lemmas = load_seen_lemmas(conn)      # every content word read so far
    history = load_episode_history(conn)

    # Episode selection — the scheduler decides which scene AND which take.
    previous_takes = []
    if episode is not None:
        episode_num = episode
        prior = [h for h in history if h["episode"] == episode_num]
        if profile is None:
            profile = profile_for_take(len(prior))
        previous_takes = [h["raw_text"] for h in prior]
    else:
        episode_num, picked_profile, previous_takes, reason = pick_next_episode(history)
        print(f"Scheduler:     {reason}")
        if episode_num is None:
            print("Nothing to generate right now. Use --episode N to force one.")
            conn.close()
            return
        profile = profile or picked_profile

    if episode_num >= len(ARC_EPISODES):
        print(f"Arc complete ({len(ARC_EPISODES)} episodes). Use --episode to regenerate one.")
        conn.close()
        return

    ep = ARC_EPISODES[episode_num]
    slug = ep["slug"]
    scene = ep["situation"]
    grammar_hint = pick_grammar_hint(recent_tags)

    # Derived from the episode scripts against the CURRENT known set — never
    # hand-maintained. See build_kana_whitelist.
    whitelist = build_kana_whitelist(known_set)
    bad_examples = audit_prompt_examples(known_set, whitelist)
    if bad_examples:
        print(f"  WARNING: prompt examples contain unwritable kanji — the model will "
              f"copy them and the repair will be rejected: {bad_examples}")

    print(f"Episode:       {episode_num + 1}/{len(ARC_EPISODES)} — {slug}")
    print(f"Scene:         {scene}")
    print(f"Can-do:        {ep['can_do']}")
    print(f"Speakers:      " + ", ".join(f"{sp['name']}({sp['register']})" for sp in ep["speakers"]))
    print(f"Register mode: {ep['register_mode']}")
    print(f"Target turns:  {ep['target_turns']}")
    print(f"Variation:     {profile} ({VARIATION_PROFILE_DESC[profile][0]}) — "
          f"take {len(previous_takes) + 1}/{ep['variation_count']}")
    print(f"Required words: {'、'.join(ep['required_words'])}")
    print(f"Grammar hint:  {grammar_hint[1]}")
    print(f"Known kanji:   {len(known_set)}")
    print(f"Kana whitelist: {len(whitelist)} word(s)")
    print()

    # Phase 1: scout + validate vocabulary
    _emit("Scouting vocabulary")
    print("Scouting safe vocabulary...")
    vocab_raw = scout_vocabulary(known_set, scene, seen=seen_lemmas)
    safe_vocab = validate_vocabulary(vocab_raw, known_set, whitelist)
    vocab_list = "\n".join(safe_vocab)
    print(f"  {len(safe_vocab)} words validated safe.")

    # Phase 2: generate
    _emit("Generating passage")
    print("Generating...")
    text = generate_text(known_set, grammar_hint, episode_num, ep, vocab_list, prev_passages,
                         recent_surfaces, whitelist=whitelist,
                         profile=profile, previous_takes=previous_takes)
    print(f"  {text}")

    # Repair loop
    accumulated_forbidden = set()
    regenerations = 0
    MAX_REGENERATIONS = 2

    for i in range(MAX_REPAIRS):
        # Whitelist case — runs BEFORE the repair path and does not count as a
        # repair. An obligatory word written in kanji is rewritten to kana in
        # place; only non-whitelisted out-of-set kanji reach repair_text.
        text, applied = apply_kana_whitelist(text, whitelist)
        if applied:
            print(f"  Kana whitelist applied in place: {', '.join(applied)}")

        violations = find_violations(text, known_set)
        if not violations:
            print(f"  Clean after {i} repair(s).")
            break
        accumulated_forbidden.update(all_unknown_kanji(violations))
        print(f"  Repair {i + 1}: {len(violations)} violation(s) — "
              + ", ".join(f'{v["word"]}({",".join(v["unknown_kanji"])})' for v in violations))

        if i >= 2 and regenerations < MAX_REGENERATIONS:
            regenerations += 1
            print(f"  Too many violations — regenerating (attempt {regenerations})...")
            text = generate_text(known_set, grammar_hint, episode_num, ep, vocab_list, prev_passages,
                                 recent_surfaces, whitelist=whitelist,
                                 profile=profile, previous_takes=previous_takes)
            print(f"  → {text}")
            accumulated_forbidden = set()
            continue

        text = repair_text(text, violations, known_set, accumulated_forbidden,
                           pinned=pinned_lines_for(ep, whitelist))
        print(f"  → {text}")
    else:
        violations = find_violations(text, known_set)
        if violations:
            if len(violations) <= SOFT_VIOLATION_LIMIT:
                print(f"  Accepting {len(violations)} soft violation(s): "
                      + ", ".join(v["word"] for v in violations))
            else:
                print(f"  Repair loop exhausted with {len(violations)} violation(s) — applying kana fallback...")
                _emit("Kana fallback")
                try:
                    text = kana_fallback(text, violations)
                    print(f"  → {text}")
                    violations = find_violations(text, known_set)
                    if violations:
                        print(f"  ERROR: kana fallback still left {len(violations)} violation(s). Aborting.")
                        conn.close()
                        return
                    print("  Clean after kana fallback.")
                except Exception as e:
                    print(f"  ERROR: kana fallback failed: {e}. Aborting.")
                    conn.close()
                    return

    # Proofreading pass — Opus checks every sentence for grammar + completeness
    _emit("Proofreading")
    print("Proofreading (Opus)...")
    text, was_changed, notes = proofread_text(text, episode=ep, whitelist=whitelist)
    if was_changed:
        print(f"  Opus corrected the passage.")
        print(f"  Notes: {notes}")
        print(f"  → {text}")
        # Re-validate kanji after proofreading — loop until clean or fall back to kana
        for attempt in range(3):
            text, _applied = apply_kana_whitelist(text, whitelist)
            violations = find_violations(text, known_set)
            if not violations:
                break
            print(f"  Post-proofread repair {attempt + 1}: {len(violations)} violation(s) — "
                  + ", ".join(f'{v["word"]}({",".join(v["unknown_kanji"])})' for v in violations))
            text = repair_text(text, violations, known_set, set(all_unknown_kanji(violations)),
                               pinned=pinned_lines_for(ep, whitelist))
            print(f"  → {text}")
        else:
            violations = find_violations(text, known_set)
            if violations:
                print(f"  Post-proofread repair exhausted with {len(violations)} violation(s) — applying kana fallback...")
                try:
                    text = kana_fallback(text, violations)
                    print(f"  → {text}")
                    violations = find_violations(text, known_set)
                    if violations:
                        print(f"  ERROR: kana fallback still left {len(violations)} violation(s). Aborting.")
                        conn.close()
                        return
                except Exception as e:
                    print(f"  ERROR: kana fallback failed: {e}. Aborting.")
                    conn.close()
                    return
    else:
        print(f"  Notes: {notes}")

    # Spoken-language minimums — counted in Python, because Opus is unreliable at
    # counting its own output. Shortfalls go back through a targeted repair.
    _emit("Checking spoken features")
    counts = spoken_feature_report(text)
    print("Spoken features: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    for attempt in range(2):
        short = spoken_feature_shortfalls(text)
        if not short:
            break
        print(f"  Spoken-feature repair {attempt + 1}: "
              + ", ".join(f"{k} {g}/{n}" for k, (g, n) in short.items()))
        try:
            candidate = repair_spoken_features(text, ep, short, whitelist, known_set)
        except Exception as e:
            print(f"  Spoken-feature repair failed ({e}) — keeping current text.")
            break
        candidate, _ = apply_kana_whitelist(candidate, whitelist)
        # If the repair still slipped an unknown kanji in, send it through the
        # normal repair path once rather than throwing the whole thing away.
        viol = find_violations(candidate, known_set)
        if viol:
            print(f"  Repair introduced unknown kanji ({', '.join(v['word'] for v in viol)}) "
                  f"— sending through repair_text...")
            try:
                candidate = repair_text(candidate, viol, known_set, all_unknown_kanji(viol),
                                        pinned=pinned_lines_for(ep, whitelist))
                candidate, _ = apply_kana_whitelist(candidate, whitelist)
            except Exception as e:
                print(f"  Follow-up repair failed ({e}) — discarded.")
                break
            if find_violations(candidate, known_set):
                print("  Still unclean — discarded.")
                break
        missing_pinned = [p for p in pinned_lines_for(ep, whitelist) if p not in candidate]
        if missing_pinned:
            print(f"  Repair dropped a pinned line {missing_pinned} — discarded.")
            break
        text = candidate
        print(f"  → {text}")
    final_short = spoken_feature_shortfalls(text)
    if final_short:
        print("  WARNING: still short after repair: "
              + ", ".join(f"{k} {g}/{n}" for k, (g, n) in final_short.items()))
    else:
        print("  All spoken-feature minimums met.")

    # Every line must end in 。！？ — the sentence splitters ignore newlines, so an
    # unterminated turn (pinned 何名様ですか, a trailing …) merges into the next
    # speaker's. Nothing below rewrites text, so this is the final form.
    text = terminate_lines(text)
    merged = sentences_spanning_lines(text)
    if merged:
        print(f"  ERROR: {len(merged)} sentence(s) still span a line break: {merged}. Aborting.")
        conn.close()
        return

    # Speaker attribution — every episode is a script now, so this always runs.
    _emit("Attributing speakers")
    print("Attributing speakers...")
    sentence_speakers = attribute_speakers(text)
    print(f"  {sentence_speakers}")

    print()
    print(f"Final text: {text}")
    print()

    title = generate_title(next_passage_number(conn), slug, profile)
    print(f"  Title: {title}")

    if looks_truncated(text):
        print(f"  ERROR: the script ends mid-line ({text.strip().splitlines()[-1]!r}) — "
              f"a rewrite was cut off. Aborting rather than saving a stump.")
        conn.close()
        return

    # ── Vocabulary novelty gate ────────────────────────────────────────────
    # Counted in Python against every word read so far, and repaired until the
    # draft clears the floor — the prompt asking for novelty was ignored and new
    # words per passage fell from ~50 to 19. Measured with a cheap word-list call,
    # not the full annotation (which costs ~6 minutes).
    novelty_target = NOVELTY_TARGET_VARIATION if profile in ("B", "C") else NOVELTY_TARGET
    fresh_pool = {w for w in safe_vocab if w not in seen_lemmas}
    for novelty_try in range(3):
        _emit("Checking new vocabulary")
        lemmas = extract_lemmas(text)
        new_words = sorted(lemmas - seen_lemmas)
        reused = sorted(lemmas & seen_lemmas)
        print(f"New vocabulary: {len(new_words)}/{novelty_target} — {'、'.join(new_words[:24])}")
        if len(new_words) >= novelty_target:
            break
        if novelty_try == 2:
            print(f"  WARNING: {novelty_target - len(new_words)} short of the novelty target.")
            break

        need = novelty_target - len(new_words)
        _emit("Adding new vocabulary")
        print(f"  Novelty repair {novelty_try + 1}: asking for {need} more unseen content words...")
        try:
            candidate = repair_novelty(text, ep, need, reused, fresh_pool, known_set, whitelist)
        except Exception as e:
            print(f"  Novelty repair failed ({e}) — keeping current text.")
            break
        candidate, _ = apply_kana_whitelist(candidate, whitelist)
        viol = find_violations(candidate, known_set)
        if viol:
            # Reaching for out-of-set kanji is this repair's failure mode (生ビール,
            # 海藻サラダ…). Fix them rather than discarding the new vocabulary.
            print(f"  Repair used unknown kanji ({', '.join(v['word'] for v in viol)}) — fixing...")
            try:
                candidate = repair_text(candidate, viol, known_set, all_unknown_kanji(viol),
                                        pinned=pinned_lines_for(ep, whitelist))
                candidate, _ = apply_kana_whitelist(candidate, whitelist)
            except Exception as e:
                print(f"  Follow-up repair failed ({e}) — discarded.")
                break
        if looks_truncated(candidate):
            print("  Discarded: the rewrite was cut off mid-line.")
            break
        candidate = terminate_lines(candidate)
        missing_pinned = [p for p in pinned_lines_for(ep, whitelist) if p not in candidate]
        still_bad = find_violations(candidate, known_set)
        if still_bad or missing_pinned or sentences_spanning_lines(candidate):
            print("  Discarded: " + ", ".join(filter(None, [
                f"unknown kanji {[v['word'] for v in still_bad]}" if still_bad else "",
                f"dropped pinned line {missing_pinned}" if missing_pinned else "",
                "merged lines" if sentences_spanning_lines(candidate) else ""])))
            break
        text = candidate
        sentence_speakers = attribute_speakers(text)   # the line count may have changed
        print(f"  → {text}")

    # ── Who says what ──────────────────────────────────────────────────────
    # Staff language in シャヤ's mouth (ご試着なさいますか) means the line is on the
    # wrong speaker. Checked in Python — the proofreader is asked about honorific
    # direction and still let it through.
    for role_try in range(2):
        bad_roles = role_violations(text)
        if not bad_roles:
            break
        _emit("Fixing who speaks")
        print(f"  Speaker-role repair {role_try + 1}: " +
              "; ".join(f"{phrase} in \"{line[:28]}…\"" for line, phrase in bad_roles))
        try:
            candidate = repair_roles(text, bad_roles, ep, known_set, whitelist)
        except Exception as e:
            print(f"  Role repair failed ({e}) — keeping current text.")
            break
        candidate, _ = apply_kana_whitelist(candidate, whitelist)
        if looks_truncated(candidate):
            print("  Discarded: the rewrite was cut off mid-line.")
            break
        candidate = terminate_lines(candidate)
        missing_pinned = [p for p in pinned_lines_for(ep, whitelist) if p not in candidate]
        bad_kanji = find_violations(candidate, known_set)
        if bad_kanji or missing_pinned or sentences_spanning_lines(candidate):
            print("  Discarded: " + ", ".join(filter(None, [
                f"unknown kanji {[v['word'] for v in bad_kanji]}" if bad_kanji else "",
                f"dropped pinned line {missing_pinned}" if missing_pinned else "",
                "merged lines" if sentences_spanning_lines(candidate) else ""])))
            break
        text = candidate
        sentence_speakers = attribute_speakers(text)
        print(f"  → {text}")
    else:
        if role_violations(text):
            print("  WARNING: staff language still in シャヤ's lines: "
                  + "; ".join(p for _, p in role_violations(text)))

    _emit("Annotating tokens")
    print("Annotating tokens...")
    tokens = annotate_text(text)
    tokens = mark_kana_forced(tokens, whitelist)
    strip_honorific_tokens(tokens)        # ご利用 → base 利用 (lib/kanji)
    tokens, n_labels = drop_label_tokens(tokens, text)
    if n_labels:
        print(f"  Dropped {n_labels} speaker-label token(s) the annotator emitted.")
    tokens = restore_terminal_tokens(tokens, text)
    forced = [t["surface"] for t in tokens if t.get("kana_forced")]
    print(f"  {len(tokens)} tokens annotated." +
          (f" kana_forced: {', '.join(forced)}" if forced else ""))
    final_new, _ = novelty_report(tokens, seen_lemmas)
    print(f"  New vocabulary (annotated): {len(final_new)} — {'、'.join(final_new[:24])}")

    # Rendered sentences / breakdowns come from token groups; audio clips and
    # speaker labels come from split_sentences(text). They must be the same list.
    n_groups = len(group_tokens_into_sentences(tokens, raw_text=text))
    n_sents = len(split_sentences(text))
    if n_groups != n_sents or len(sentence_speakers) != n_sents:
        print(f"  ERROR: sentence alignment broken — {n_groups} token groups, "
              f"{n_sents} sentences, {len(sentence_speakers)} speaker labels. Aborting.")
        conn.close()
        return

    # Pitch from the accent dictionary + rules (lib/pitch), not the annotator's
    # guess: token pitch_accent where the dictionary knows the word, and one
    # accent-phrase line per sentence.
    print("Computing pitch...")
    try:
        sentence_pitch = apply_pitch(tokens, text)
        print(f"  pitch lines for {sum(p is not None for p in sentence_pitch)}/{len(sentence_pitch)} sentences")
    except Exception as e:
        sentence_pitch = None
        print(f"  pitch skipped ({e})")

    _emit("Generating sentence breakdowns")
    print("Generating sentence breakdowns...")
    breakdowns = generate_breakdowns(text, tokens)
    print(f"  {len(breakdowns)} breakdown(s) generated.")

    kanji_coverage = set(c for c in text if c in known_set)
    grammar_tags = extract_grammar_tags(tokens)

    if dry_run:
        print()
        print("--- DRY RUN — not saving ---")
        print(json.dumps(tokens, ensure_ascii=False, indent=2))
        conn.close()
        return

    passage_id = save_passage(conn, text, tokens, kanji_coverage, grammar_tags,
                              title=title, sentence_breakdowns=breakdowns,
                              arc_episode=episode_num, sentence_speakers=sentence_speakers,
                              variation_profile=profile)
    if sentence_pitch is not None:
        with conn.cursor() as cur:
            cur.execute("UPDATE passages SET sentence_pitch=%s::jsonb WHERE id=%s",
                        (json.dumps(sentence_pitch, ensure_ascii=False), passage_id))
        conn.commit()

    _emit("Generating audio")
    print("Generating audio...")
    try:
        audio = generate_passage_audio(str(passage_id), text,
                                       sentence_speakers=sentence_speakers,
                                       tokens=tokens)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE passages SET audio_url=%s, sentence_audio_urls=%s::jsonb,"
                " sentence_speakers=%s::jsonb WHERE id=%s",
                (audio["audio_url"], json.dumps(audio["sentence_audio_urls"]),
                 json.dumps(sentence_speakers) if sentence_speakers else None,
                 passage_id),
            )
        conn.commit()
        print(f"  Audio generated.")
    except Exception as e:
        print(f"  Audio skipped ({e}). Add google-credentials.json to enable TTS.")
    print(f"  Saved passage {passage_id}")
    # Kanji learned since older passages were written: their kana words switch over.
    _emit("Updating older passages with newly known kanji")
    try:
        from lib.kana_upgrade import upgrade_passages
        upgrade_passages(conn)
    except Exception as e:
        print(f"  Kana upgrade skipped ({e})")
        conn.rollback()
    conn.close()
    return str(passage_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--episode", type=int, default=None,
                        help="Episode index (0-based). Default: auto-advance.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--profile", choices=VARIATION_PROFILES, default=None,
                        help="Force a variation profile (A standard, B complication, "
                             "C comprehension breakdown). Default: next unused take.")
    args = parser.parse_args()
    run(episode=args.episode, dry_run=args.dry_run, profile=args.profile)

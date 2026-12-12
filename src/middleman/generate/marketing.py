"""The general playbook: marketing rules that hold for every project, whatever it sells.

Each project also has its own playbook, measured from its competitors (analyze/playbook.py): that one decides the
angle, hook type and format for the niche. These rules sit on top of it for every brand: how a post is built
around one promise and one call to action, how ideas are chosen, and how to read the results. They are written
for any goal (an app download, a purchase, a booking, a sign-up, a form, a DM): "the action" below is whatever
the brand's call to action asks for.

Source: 100 transcribed reels of a consumer-app founder who teaches organic marketing (Dec 2026, see
private/jake-coppen-playbook.md), with the app-only details made general. Prompts get only the parts they use:
POST goes to the video and carousel writers, PLAN to the idea engine; the bot shows all of it (📋 Playbook →
🌍 General playbook).
"""

from __future__ import annotations

import re

POST = """## Every post: one promise, delivered, then one action (any product, any niche)
- Three parts: hook → value → call to action. The hook (the first 2-3 seconds, or the cover slide) promises
  something specific; the middle delivers exactly that promise; the end asks for one action.
- Value first, the brand second. Teach, show or entertain; the brand comes in as the thing that helps (one scene
  of the story, or "by the way, this is what we built for it"), never as an ad that interrupts. People swipe
  away from "buy now, buy now".
- Show the brand solving a pain the viewer already feels, at the moment they feel it.
- The call to action asks for one thing (the one in the brand profile) and makes it easy. It says three things:
  1. what: the brand or the offer, by name;
  2. where and how: the exact next step (link in bio, the store, comment a keyword, send a DM, fill in the form,
     book, call, come to the address);
  3. why: what they get, shown and not just claimed (the picture shows the result or the product at work).
- If a viewer can't tell in one second what to do next, it is not a call to action.
- A keyword call to action ("comment X and I'll send it to you") turns viewers into conversations and brings
  comments; use it when someone can answer the messages.
- Cut every line that doesn't move the promise forward."""

PLAN = """## Choosing what to post
- Ideas come from what already works: posts that beat their own account's usual views, especially on small
  accounts (a small account's breakout is a format people want that few people make yet). Take the pattern
  (format, hook type, structure), never the content.
- Be early: the first versions of a new format or trend get the lift; late copies get little.
- Most posts give value (teach, answer a real question, tell a story, take a clear stance); fewer ask directly.
  Value posts bring reach, direct asks bring customers; a plan needs both.
- An idea must matter to the people who could buy: a real problem they feel, not a topic that only gets views.
- Repeat winners: a new hook on a proven idea, the same idea from a new angle, or the winner reposted. One format
  that works beats ten new ones.
- Volume beats polish: a few posts bring most of the views, so more posts mean more chances at a winner. Months of
  steady posting beat a burst."""

DIAGNOSE = """## Reading the results
- Low views: a hook problem. Platforms show the posts that hold people longest to the most people; if people
  don't stop and stay, nothing else in the post matters.
- Views but no action: a call-to-action or offer problem. The action is whatever the post is for: downloads for
  an app, orders for a shop, bookings or calls for a service, applications or consultations for a school,
  sign-ups or demo requests for software, filled forms, DMs. Make the call to action clearer (what, where, why),
  show the product working, and make the next step shorter.
- Clicks but no customers: the problem is after the post (the landing page, the store page, the form, the price
  or the offer itself).
- Nothing converts, whatever you change: check the offer. Why would someone buy, book or sign up? If there is no
  clear answer, fix the product before the marketing.
- What platforms reward most: watch time (people stay), shares (people bring others) and saves (people come
  back). Likes count least."""

HABITS = """## Habits that compound
- Organic first: a customer from a free post costs nothing, a customer from an ad is paid for every time. Spend
  ad money only on posts that already won organically.
- Build demand before a launch: the same posts can fill a waitlist, a pre-order or a launch list.
- An audience first makes every launch easier. Starting from zero, a few weeks of pure value posts (asking to
  follow) before selling give each new post a first group of viewers who engage.
- Keep going: posts keep collecting views after the day they go up, so consistency compounds.
- Every week: find the winners, make variations of their hook, repost them. Test variations where the platform
  allows it (e.g. Instagram trial reels).
- Keep the profile alive: an active story, a clear bio and a link to the one next step, so profile visitors
  follow or act."""

TITLE = "🌍 General playbook"
INTRO = ("Marketing rules for every project, whatever it sells. Each project's own playbook (from its "
         "competitors) decides the niche's angles, hooks and formats; these rules sit on top of it.")


def _unwrap(text: str) -> str:
    """Join the wrapped continuation lines (kept short for the code) so each rule is one line in Telegram."""
    out: list[str] = []
    for line in text.split("\n"):
        if out and line.startswith("  ") and not re.match(r"\s*\d+\.\s", line):
            out[-1] += " " + line.strip()
        else:
            out.append(line)
    return "\n".join(out)


def markdown() -> str:
    """The whole general playbook, for people (the bot's 📋 Playbook screen)."""
    return "\n\n".join([f"# {TITLE}", f"_{INTRO}_", *(_unwrap(t) for t in (POST, PLAN, DIAGNOSE, HABITS))])

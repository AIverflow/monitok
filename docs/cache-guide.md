# Reading the Cache page

The `/cache` page answers one question: how much do your agents pay because the provider's prompt cache did not work? This guide walks through its six cards. Red numbers on each screenshot match the numbered notes under it.

## Three words first

- **Cache share** of a call = prompt tokens served from cache / all prompt tokens (`cache read / (input + cache read + cache write)`). An agent loop that works well sits above 90%.
- **Cache break** = a successful call whose cache share fell under 80%. Monitok sorts them in three kinds:
  - **partial**: some of the prompt came from cache, the rest was sent again.
  - **miss**: nothing came from cache, in a conversation already longer than 2 messages.
  - **new**: nothing came from cache, but the conversation has at most 2 messages. That is a normal first call, so the Cache page leaves it out.
- **Re-sent tokens** = what a break sent at full price instead of the cache price (input + cache write). **Extra cost** = those tokens at their real rates, minus the same tokens at the cache-read rate: what the break cost you on top of a warm cache. Prices are Monitok's estimates from the price tables, not invoices.

Each break also gets a **cause**, from the time since the previous call of the same session:

| Cause | Meaning | Usual fix |
|---|---|---|
| Expired | The previous call was longer ago than the cache lifetime (5 min, or 1 h when the call wrote a 1 h cache) | Fewer long pauses inside a session, or a longer cache lifetime where the provider sells one |
| Prompt changed | The previous call was recent, so the cache was warm: the start of the prompt itself changed | Keep the start of the prompt stable: no timestamp in the system prompt, same tool list in the same order, no edit of old messages |
| No previous call | Nothing earlier in the chosen period | Usually harmless: the first call after the period starts |

## Controls shared by the cards

- The period buttons at the top (`1H`, `3H`, `D`, `W`, `M`, or a custom range) and the app, provider and model filters (`show filters`) scope every card.
- **Tokens | $ | %** switches the measure: re-sent tokens, extra cost, or a share.
- **Top 8 | 16** sets how many models a card draws.
- The grey line under a title says what the card answers; click it for the card's own short help.
- The gear hides a card or changes its settings. Every choice is kept in the browser.

## 1. Models that lose the most

![Models that lose the most: one bar per model, split by cause](media/cache-guide/1-models-that-lose.png)

*Which models re-send the most?*

1. Measure. `%` = re-sent tokens as a share of all the model's prompt tokens; only models with at least 10 breaks are drawn, so 4 breaks on a tiny model do not read as 50%.
2. Gold = **expired**: the session waited longer than the cache lifetime.
3. Red = **prompt changed**: the cache was warm, the prompt was not the same.
4. Grey = **no previous call** in the period.
5. Label = total for the model, then the number of breaks: `3.2M · 124` = 3.2M tokens re-sent over 124 breaks.

**What to do:** start with the longest bar and look at its main colour. Mostly red: something in that agent rewrites the start of its prompt. Mostly gold: its sessions pause too long between calls.

## 2. Cache hit per model

![Cache hit per model: one line per model over time](media/cache-guide/2-cache-hit-per-model.png)

*Share of the prompt served from cache, per model, over time.*

1. One line per model. A line that stays low (here hy4-flash, about 10%) is a model whose cache barely works: check that the provider or route caches this model at all.
2. The label at the right end = the model's last value. A gap in a line = no call in that slot.

**What to do:** healthy models hug the top. Short dips are single breaks, the other cards tell which and why. A line that is low all the time is a setup problem, not bad luck.

## 3. The biggest cache breaks

![The biggest cache breaks: one mark per break over time](media/cache-guide/3-biggest-breaks.png)

*Which few breaks lost the most?*

1. Measure: tokens re-sent or extra cost (log scale), or cache share (with the 80% line).
2. **Show** keeps only the biggest 5%, 10% or 20% of the breaks, or all of them.
3. **Cache hits** adds the calls that stayed above 80% as faint dots (one in ten, or all), to see breaks against normal traffic.
4. The summary does the sum: here the biggest 20% of the breaks make 71% of all tokens re-sent.
5. Circle = **partial** break.
6. Triangle = **miss**: nothing read from cache in a running conversation.

Colour = model; hover a mark for its details.

**What to do:** a few marks usually carry most of the loss. Hover the highest ones: the same app or session coming back points to one fixable cause.

## 4. Cold cache by slot

![Cold cache by slot: stacked bars per time slot, traffic line](media/cache-guide/4-cold-cache-by-slot.png)

*What did each model send again because its cache was cold?*

1. Measure. `%` = re-sent share of all prompt tokens of the slot, so a bar reads as how cold that slot was.
2. **Line** switches the white line between all tokens used in the slot and its number of calls.
3. Total over the period.
4. One bar per time slot, one colour per model (the 7 biggest, the rest as Other).
5. The white line (right axis) = traffic of the slot.

**What to do:** compare bars with the line. A tall bar under a busy line is the cost of a lot of work. A tall bar under a flat line is waste: little work, much re-sent.

## 5. Cache discount, per model

![Cache discount, per model: one small chart per model](media/cache-guide/5-cache-discount-per-model.png)

*How much cheaper is each model's prompt when it comes from cache, and where does each model sit?*

Each cell is one model: x = cache share from 0% to 100%, y = price per 1M prompt tokens (log scale).

1. Price per 1M prompt tokens with no cache (the input price).
2. Price per 1M when everything comes from cache, then the discount: `x20` = cache reads are 20 times cheaper than input.
3. The model's cache share over the whole period.
4. Dots = the model's time slots, placed at their cache share and the price actually paid. Bigger dot = more prompt tokens, darker = more calls.
5. The pale vertical bar marks the overall cache share (the number in 3).

**What to do:** dots far down the right end of the curve are cheap prompts. A model with a big discount (x20, x50) and dots spread to the left is where cache breaks cost the most.

## 6. Price paid vs cache share, top models

![Price paid vs cache share: all models on one chart](media/cache-guide/6-price-vs-cache-share.png)

*The same as card 5, all models on one chart.*

1. The cache discount of each model (input price / cache-read price). Hover a model to keep only its curve.
2. Each curve starts at the model's input price at 0% cache and falls to its cache-read price at 100%.
3. Dots = time slots, as in card 5.

A dot **above** its curve paid a dearer rate than the list price (cache writes, peak hours, a long-prompt price tier); a dot below it, a cheaper one.

**What to do:** read it as a price list. Two models at the same cache share can differ in price by orders of magnitude; the steeper the curve, the more a cache break on that model costs.

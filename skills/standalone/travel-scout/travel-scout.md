---json
{
  "schema_version": "1.0",
  "name": "travel-scout",
  "version": "1.0.1",
  "title": "Travel scout",
  "summary": "Finds restaurants, hotels and flight, train and bus prices on several websites and compares them in one table with sources.",
  "description": "Travel scout looks things up on the web for a trip or an evening out and compares what several sites say. It finds flights, trains, buses and ferries between two places on a date with operator, departure, arrival, duration and price; hotels and other places to stay with rating and price per night; and restaurants or cafes near the user or in a named place by kitchen, rating, price level and opening hours, also only those open now. Prices are shown in the user's own currency with the original amount. 'Near me' means the city in Settings; 'tomorrow' and 'this weekend' are worked out from the local date. The result is a short table with the sources, the time it was checked and the sites that had to be skipped. It only reads: it never books, pays or signs in. A request for a whole itinerary also goes to the trip planner.",
  "category": "travel",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "restaurants near me",
      "places to eat",
      "where to eat",
      "open now",
      "cheap flights",
      "flight prices",
      "flights from",
      "train tickets",
      "train prices",
      "bus tickets",
      "bus fares",
      "ferry tickets",
      "compare prices for a trip",
      "hotels in",
      "cheap hotels",
      "places to stay",
      "how to get from",
      "travel costs"
    ],
    "patterns": [
      "\\b(?:flights?|fly(?:ing)?|planes?|trains?|rail|bus(?:es)?|coach(?:es)?|ferr(?:y|ies)|tickets?|fares?)\\b.{0,60}\\b(?:from|to|between)\\s+\\p{L}",
      "\\b(?:restaurants?|caf[eé]s?|bistros?|pizzerias?|places?\\s+to\\s+eat|food\\s+places?)\\b.{0,60}\\b(?:near|nearby|around|in|open|close\\s+by)\\b",
      "\\bwhere\\s+(?:can|could|should|do)\\s+(?:i|we)\\s+(?:eat|have\\s+(?:lunch|dinner|breakfast)|stay|sleep)\\b",
      "\\b(?:hotels?|hostels?|guest\\s?houses?|accommodation|places?\\s+to\\s+stay)\\b.{0,60}\\b(?:in|near|nearby|around|for|under)\\b",
      "\\bget\\s+from\\s+\\p{L}[\\p{L} '-]{1,40}\\s+to\\s+\\p{L}"
    ],
    "intents": []
  },
  "inputs": {
    "type": "object",
    "properties": {
      "kind": {
        "type": "string",
        "description": "food: restaurants; stays: hotels; transport: flights, trains, buses, ferries",
        "enum": [
          "food",
          "stays",
          "transport"
        ]
      },
      "place": {
        "type": "string",
        "description": "Where to eat or stay; leave it out for near me",
        "maxLength": 120
      },
      "from": {
        "type": "string",
        "description": "Start of the journey; leave it out for the user's city",
        "maxLength": 120
      },
      "to": {
        "type": "string",
        "description": "Destination of the journey",
        "maxLength": 120
      },
      "mode": {
        "type": "string",
        "description": "Only this kind of transport",
        "enum": [
          "flight",
          "train",
          "bus",
          "ferry"
        ]
      },
      "date": {
        "type": "string",
        "description": "The day in the user's words or as YYYY-MM-DD",
        "maxLength": 60
      },
      "return_date": {
        "type": "string",
        "description": "Day of the way back, or of checking out",
        "maxLength": 60
      },
      "cuisine": {
        "type": "string",
        "description": "Kind of food",
        "maxLength": 60
      },
      "budget": {
        "type": "string",
        "description": "Highest price, such as 120 EUR",
        "maxLength": 40
      },
      "open_now": {
        "type": "boolean",
        "description": "Only places that are open right now"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "table": {
        "type": "array",
        "description": "The comparison as lines of a table",
        "items": {
          "type": "string"
        }
      },
      "skipped": {
        "type": "array",
        "description": "Sites that could not be read, with the reason",
        "items": {
          "type": "string"
        }
      },
      "checked": {
        "type": "string",
        "description": "When the sites were read"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "text.fields",
    "context.here",
    "web.compare",
    "planner.trip"
  ],
  "procedure": [
    {
      "id": "ask",
      "title": "Work out what is wanted",
      "tool": "text.fields",
      "args": {
        "text": "{{context.user_text}}",
        "given": {
          "kind": "{{input.kind}}",
          "place": [
            "{{input.place}}",
            "{{input.from}}"
          ],
          "destination": "{{input.to}}",
          "mode": "{{input.mode}}",
          "when": "{{input.date}}",
          "until": "{{input.return_date}}",
          "cuisine": "{{input.cuisine}}",
          "budget": "{{input.budget}}",
          "open_now": "{{input.open_now}}"
        },
        "words": {
          "day": [
            "(?:mon|tues|wednes|thurs|fri|satur|sun)day"
          ],
          "month": [
            "jan(?:uary)?",
            "feb(?:ruary)?",
            "mar(?:ch)?",
            "apr(?:il)?",
            "may",
            "june?",
            "july?",
            "aug(?:ust)?",
            "sept?(?:ember)?",
            "oct(?:ober)?",
            "nov(?:ember)?",
            "dec(?:ember)?"
          ],
          "not_a_place": [
            "me",
            "my",
            "our",
            "here",
            "there",
            "town",
            "now",
            "today",
            "tonight",
            "tomorrow",
            "this",
            "next",
            "most",
            "least",
            "the",
            "an?",
            "any",
            "some",
            "time",
            "<<day>>s?",
            "<<month>>"
          ],
          "place": [
            "(?!<<not_a_place>>\\b)\\p{L}[\\p{L}'’. -]{1,40}?"
          ],
          "after_a_place": [
            "by",
            "on",
            "for",
            "from",
            "to",
            "in",
            "at",
            "near",
            "with",
            "under",
            "below",
            "up",
            "less",
            "max",
            "within",
            "leaving",
            "departing",
            "returning",
            "return",
            "until",
            "and",
            "or",
            "that",
            "which",
            "please",
            "pls",
            "today",
            "tonight",
            "tomorrow",
            "this",
            "next",
            "open",
            "now",
            "cheap\\p{L}*",
            "<<day>>",
            "price[sd]?",
            "fares?",
            "costs?",
            "timetable",
            "schedule",
            "<<vehicle>>"
          ],
          "end": [
            "(?=\\s+<<after_a_place>>\\b|\\s*[,.?!:;()]|\\s+\\d|\\s*$)"
          ],
          "date": [
            "(?:the\\s+)?day\\s+after\\s+tomorrow",
            "tomorrow",
            "today",
            "tonight",
            "(?:this|next)\\s+(?:week-?end|week|month|<<day>>)",
            "<<day>>",
            "in\\s+\\d{1,2}\\s+(?:days?|weeks?)",
            "\\d{4}-\\d{2}-\\d{2}",
            "\\d{1,2}(?:st|nd|rd|th)?\\s+(?:of\\s+)?<<month>>\\b(?:\\s+\\d{4})?",
            "<<month>>\\s+\\d{1,2}(?:st|nd|rd|th)?\\b(?:,?\\s+\\d{4})?",
            "\\d{1,2}[/.]\\d{1,2}(?:[/.]\\d{2,4})?"
          ],
          "vehicle": [
            "flights?",
            "fly(?:ing)?",
            "planes?",
            "airfares?",
            "trains?",
            "rail(?:way)?",
            "bus(?:es)?",
            "coach(?:es)?",
            "ferr(?:y|ies)",
            "tickets?",
            "fares?"
          ],
          "kitchen": [
            "sushi",
            "japanese",
            "ramen",
            "thai",
            "italian",
            "pizza",
            "pasta",
            "indian",
            "curry",
            "chinese",
            "dim\\s?sum",
            "mexican",
            "tacos?",
            "french",
            "greek",
            "turkish",
            "kebab",
            "korean",
            "vietnamese",
            "pho",
            "lebanese",
            "persian",
            "moroccan",
            "ethiopian",
            "spanish",
            "tapas",
            "portuguese",
            "peruvian",
            "brazilian",
            "sri\\s+lankan",
            "nepali",
            "indonesian",
            "malaysian",
            "seafood",
            "fish",
            "steak",
            "burgers?",
            "bbq",
            "barbecue",
            "vegan",
            "vegetarian",
            "halal",
            "kosher",
            "gluten[- ]free",
            "brunch",
            "breakfast",
            "coffee",
            "bakery",
            "dessert",
            "ice\\s+cream"
          ],
          "eat": [
            "restaurants?",
            "caf[eé]s?",
            "bistros?",
            "pizzerias?",
            "diners?",
            "eater(?:y|ies)",
            "brunch",
            "places?\\s+(?:to\\s+eat|for\\s+(?:lunch|dinner|breakfast))",
            "food\\s+places?",
            "takeaways?"
          ],
          "stay": [
            "hotels?",
            "hostels?",
            "guest\\s?houses?",
            "motels?",
            "resorts?",
            "b&bs?",
            "bed\\s+and\\s+breakfasts?",
            "accommodation",
            "lodging",
            "places?\\s+to\\s+stay",
            "holiday\\s+(?:flats?|apartments?)"
          ]
        },
        "patterns": {
          "destination": [
            "\\bfrom\\s+<<place>>\\s+to\\s+(?P<destination><<place>>)<<end>>",
            "\\b(?:<<vehicle>>|travel|go|going|get|way)\\s+to\\s+(?P<destination><<place>>)<<end>>",
            "\\bbetween\\s+<<place>>\\s+and\\s+(?P<destination><<place>>)<<end>>",
            "\\p{L}\\s+to\\s+(?P<destination><<place>>)<<end>>"
          ],
          "place": [
            "\\bfrom\\s+(?P<place><<place>>)(?=\\s+(?:to|for|by|on|in|at|and|<<date>>)\\b|\\s*[,.?!]|\\s*$)",
            "\\bbetween\\s+(?P<place><<place>>)\\s+and\\s+\\p{L}",
            "\\b(?:in|around|near|nearby|close\\s+to)\\s+(?:the\\s+)?(?:(?:old\\s+town|(?:city\\s+)?cent(?:er|re)|middle)\\s+of\\s+)?(?P<place><<place>>)<<end>>",
            "\\b<<vehicle>>\\s+(?P<place><<place>>)\\s+to\\s+\\p{L}"
          ],
          "when": [
            "\\b(?P<when><<date>>)\\b"
          ],
          "until": [
            "\\b(?:until|till|return(?:ing)?(?:\\s+on)?|back\\s+on|check(?:ing)?\\s+out(?:\\s+on)?)\\s+(?P<until><<date>>)\\b"
          ],
          "cuisine": [
            "\\b(?P<cuisine><<kitchen>>)\\b"
          ],
          "budget": [
            "\\b(?:under|below|less\\s+than|up\\s+to|at\\s+most|max(?:imum)?(?:\\s+of)?|cheaper\\s+than|no\\s+more\\s+than|budget(?:\\s+of|\\s+is)?)\\s+(?P<budget>(?:[$€£¥₹₩]|rs\\.?|[a-z]{3})?\\s?\\d[\\d.,]*(?:\\s?(?:euros?|dollars?|pounds?|rupees?|yen|(?-i:[A-Z]{3})\\b|[$€£¥₹₩]))?)"
          ],
          "open_now": [
            "\\b(?P<open_now>(?:still\\s+)?open\\s+(?:right\\s+)?now|still\\s+open|open\\s+at\\s+the\\s+moment)\\b"
          ],
          "days": [
            "\\b(?P<days>\\d{1,2})[- ]?(?:days?|nights?)\\b"
          ],
          "plan": [
            "\\b(?P<plan>itinerary|day[- ]by[- ]day|plan\\b.{0,30}\\b(?:trip|holiday|vacation|getaway|days?|weekend))\\b"
          ]
        },
        "choices": {
          "kind": {
            "food": [
              "\\b<<eat>>\\b",
              "\\bwhere\\s+(?:can|could|should|do)\\s+(?:i|we)\\s+(?:eat|have\\s+(?:lunch|dinner|breakfast))\\b",
              "\\b<<kitchen>>\\s+(?:food|places?|spots?|shops?|bars?|near|nearby)\\b"
            ],
            "stays": [
              "\\b<<stay>>\\b",
              "\\bwhere\\s+(?:can|could|should|do)\\s+(?:i|we)\\s+(?:stay|sleep)\\b"
            ],
            "transport": [
              "\\b<<vehicle>>\\b",
              "\\bget\\s+(?:from|to)\\b",
              "\\bfrom\\s+\\p{L}.{1,60}\\s+to\\s+\\p{L}"
            ]
          },
          "mode": {
            "flight": [
              "\\b(?:flights?|fly(?:ing)?|planes?|airfares?)\\b"
            ],
            "train": [
              "\\b(?:trains?|rail(?:way)?)\\b"
            ],
            "bus": [
              "\\b(?:bus(?:es)?|coach(?:es)?)\\b"
            ],
            "ferry": [
              "\\bferr(?:y|ies)\\b"
            ]
          }
        }
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "here",
      "title": "Check the place, the date and your currency",
      "tool": "context.here",
      "args": {
        "place": "{{steps.ask.found.place}}",
        "when": "{{steps.ask.found.when}}",
        "until": "{{steps.ask.found.until}}"
      },
      "on_fail": "abort",
      "confirm": false
    },
    {
      "id": "fares",
      "title": "Compare the ways to travel",
      "tool": "web.compare",
      "when": {
        "var": "steps.ask.found.kind",
        "op": "eq",
        "value": "transport"
      },
      "args": {
        "about": "{{steps.ask.found.mode|default:\"flight, train or bus\"}} from {{steps.here.place|default:\"here\"}} to {{steps.ask.found.destination|default:\"the destination\"}} {{steps.here.date_text|default:\" \"}}",
        "find": "timetable and fares {{steps.here.place|default:\" \"}} {{steps.ask.found.destination|default:\" \"}}",
        "searches": [
          "{{steps.ask.found.mode|default:\"flight train bus\"}} {{steps.here.place|default:\" \"}} to {{steps.ask.found.destination|default:\" \"}} price {{steps.here.date_text|default:\" \"}} {{steps.here.until_text|default:\" \"}}",
          "{{steps.ask.found.mode|default:\"flight train bus\"}} {{steps.here.place|default:\" \"}} {{steps.ask.found.destination|default:\" \"}} timetable and fares"
        ],
        "columns": [
          {
            "name": "operator",
            "title": "Operator",
            "kind": "text",
            "hint": "airline airlines carrier company line bus train operated by"
          },
          {
            "name": "departs",
            "title": "Departs",
            "kind": "time",
            "hint": "departure depart leaves start outbound"
          },
          {
            "name": "arrives",
            "title": "Arrives",
            "kind": "time",
            "hint": "arrival arrive end"
          },
          {
            "name": "duration",
            "title": "Duration",
            "kind": "duration",
            "hint": "travel time journey length"
          },
          {
            "name": "price",
            "title": "Price",
            "kind": "price",
            "hint": "fare ticket cost from total",
            "skip": [
              "save",
              "deposit",
              "cashback",
              "discount",
              "voucher",
              "baggage",
              "seat fee",
              "insurance"
            ]
          }
        ],
        "need": [
          "price"
        ],
        "sort": "price",
        "max_price": "{{steps.ask.found.budget}}",
        "rows": 6,
        "avoid": [
          "youtube.com",
          "facebook.com",
          "instagram.com",
          "tiktok.com",
          "x.com",
          "reddit.com",
          "wikipedia.org",
          "quora.com",
          "pinterest.com"
        ]
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "food",
      "title": "Compare restaurants",
      "tool": "web.compare",
      "when": {
        "var": "steps.ask.found.kind",
        "op": "eq",
        "value": "food"
      },
      "args": {
        "about": "{{steps.ask.found.cuisine|default:\"good\"}} restaurants in {{steps.here.place|default:\"this area\"}}",
        "find": "{{steps.ask.found.cuisine|default:\" \"}} restaurants {{steps.here.place|default:\" \"}} list",
        "searches": [
          "best {{steps.ask.found.cuisine|default:\" \"}} restaurants in {{steps.here.near|default:\" \"}} opening hours rating",
          "{{steps.ask.found.cuisine|default:\"popular\"}} restaurants {{steps.here.near|default:\" \"}} reviews prices"
        ],
        "columns": [
          {
            "name": "name",
            "title": "Restaurant",
            "kind": "text",
            "hint": "name place"
          },
          {
            "name": "kitchen",
            "title": "Kitchen",
            "kind": "text",
            "hint": "cuisine kitchen food type specialities"
          },
          {
            "name": "rating",
            "title": "Rating",
            "kind": "rating",
            "hint": "score stars reviews"
          },
          {
            "name": "price",
            "title": "Price",
            "kind": "price",
            "hint": "average price per person",
            "skip": [
              "delivery",
              "voucher",
              "discount",
              "deposit"
            ]
          },
          {
            "name": "hours",
            "title": "Opening hours",
            "kind": "hours",
            "hint": "open hours today"
          }
        ],
        "need": [
          "name"
        ],
        "sort": "-rating",
        "max_price": "{{steps.ask.found.budget}}",
        "open_now": "{{steps.ask.found.open_now}}",
        "rows": 6,
        "avoid": [
          "youtube.com",
          "facebook.com",
          "instagram.com",
          "tiktok.com",
          "x.com",
          "reddit.com",
          "wikipedia.org",
          "quora.com",
          "pinterest.com"
        ]
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "stays",
      "title": "Compare places to stay",
      "tool": "web.compare",
      "when": {
        "var": "steps.ask.found.kind",
        "op": "eq",
        "value": "stays"
      },
      "args": {
        "about": "hotels in {{steps.here.place|default:\"this area\"}} {{steps.here.date_text|default:\" \"}}",
        "find": "hotels rooms prices {{steps.here.place|default:\" \"}}",
        "searches": [
          "hotels in {{steps.here.near|default:\" \"}} price per night {{steps.here.date_text|default:\" \"}}",
          "best value hotels {{steps.here.near|default:\" \"}} rating price"
        ],
        "columns": [
          {
            "name": "name",
            "title": "Place",
            "kind": "text",
            "hint": "hotel hostel name property"
          },
          {
            "name": "area",
            "title": "Area",
            "kind": "text",
            "hint": "area district location address neighbourhood distance"
          },
          {
            "name": "rating",
            "title": "Rating",
            "kind": "rating",
            "hint": "score stars reviews"
          },
          {
            "name": "price",
            "title": "Price per night",
            "kind": "price",
            "hint": "night rate from total",
            "skip": [
              "save",
              "deposit",
              "cashback",
              "discount",
              "voucher",
              "breakfast",
              "parking",
              "city tax",
              "cleaning fee"
            ]
          }
        ],
        "need": [
          "price"
        ],
        "sort": "price",
        "max_price": "{{steps.ask.found.budget}}",
        "rows": 6,
        "avoid": [
          "youtube.com",
          "facebook.com",
          "instagram.com",
          "tiktok.com",
          "x.com",
          "reddit.com",
          "wikipedia.org",
          "quora.com",
          "pinterest.com"
        ]
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "trip",
      "title": "Hand the itinerary to the trip planner",
      "tool": "planner.trip",
      "when": {
        "var": "steps.ask.found.plan",
        "op": "truthy"
      },
      "args": {
        "destination": "{{steps.ask.found.destination|default:\"your destination\"}}",
        "days": "{{steps.ask.found.days|default:3}}",
        "start_date": "{{steps.here.date}}"
      },
      "on_fail": "skip",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "network": "internet",
    "boundaries": [
      "Only reads public pages. It never books, reserves, pays, signs in or fills in a form.",
      "A site that blocks automated browsers or asks for a sign-in is named and skipped, never worked around.",
      "Every price, time and rating comes from a page that was read; nothing is filled in from memory.",
      "Prices are estimates of the moment they were checked, not offers.",
      "'Near me' uses the city in Settings. It never asks the device for its position."
    ]
  },
  "limits": {
    "max_runtime_s": 420,
    "max_steps": 6,
    "max_calls_per_hour": 30
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [
      "browser"
    ],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Cheap flights from Lisbon to Madrid tomorrow",
      "expected": "A table with operator, times, duration, price and source, cheapest first",
      "inputs": {
        "kind": "transport",
        "mode": "flight",
        "from": "Lisbon",
        "to": "Madrid",
        "date": "tomorrow"
      }
    },
    {
      "prompt": "How do I get from Kandy to Galle by bus on 24 December?",
      "expected": "Buses with times, prices and sources",
      "inputs": {
        "kind": "transport",
        "mode": "bus",
        "from": "Kandy",
        "to": "Galle",
        "date": "24 December"
      }
    },
    {
      "prompt": "Good Thai restaurants near me that are open now",
      "expected": "Restaurants around the city in Settings with rating, price level and opening hours",
      "inputs": {
        "kind": "food",
        "cuisine": "thai",
        "open_now": true
      }
    },
    {
      "prompt": "Find a hotel in Vienna for next Friday, at most 120 EUR",
      "expected": "Places to stay within the budget with rating, price per night and source",
      "inputs": {
        "kind": "stays",
        "place": "Vienna",
        "date": "next Friday",
        "budget": "120 EUR"
      }
    }
  ],
  "disclaimer": "Estimates from the sites named, at the time given. Prices, times and opening hours change: check them on the site before you go or book."
}
---
# Travel scout

## What it is

A look at several websites at once for a trip or an evening out: flights, trains, buses and ferries between two places,
places to stay, and restaurants. Elvin reads the sites in the built-in browser and puts what they say side by side.

## When to use

Use it when you want to know what is on offer and what it costs: a journey on a certain day, a room in a city, a
restaurant near you that is open now. For a whole plan, day by day, use the trip planner; if you ask for both in one
message, the trip planner gets its part.

## How to use

Say what you need in a sentence: from where to where, when, and your limit if you have one. Without a start or a place,
Elvin takes the city from **Settings → Location**. Without a day it compares without one. Prices appear in your price
currency (**Settings → Location**), with the original in brackets.

The sites are read one after the other, so a comparison takes half a minute to two minutes. You can watch it in the
built-in browser.

## Instructions

- Show the comparison as a table: copy the lines of `table` exactly as they are, every number included. Never add a row, a
  price, a time or a rating that is not in it.
- In the last column, put the number of the source in square brackets after the name of the site, as in `example.com [1]`.
- Above the table, say in one or two sentences what stands out. Take the cheapest, the quickest and the best rated from
  `stands_out`, which is worked out from the numbers, with the same name and price. Never call another row the cheapest.
  Add what speaks against it (a night journey, a long change, few reviews).
- Below the table, say in one line when it was checked and that prices are estimates. Mention what `notes` say, such as
  converted prices or rows that come from a search result.
- Name the sites in `skipped` with the reason in one short sentence. Offer to open one of them so that the user can look
  for themselves. Never suggest a way around a bot check.
- If the place came from Settings ("yours": true), say which city was used. If no day was given, say that the prices are
  not for a certain day.
- If nothing was found, say so and say why. Never give prices, times or opening hours from memory. If no comparison ran at
  all, offer to make one.
- Never say that something was booked or reserved. If the user wants to book, offer to open the page; they book it
  themselves.
- If the trip planner made a plan, mention it in one sentence. Its link is shown under the reply.

## Safety & limits

- It only reads. It never books, pays, signs in, sends a form or leaves your name anywhere.
- Sites with a bot check or a sign-in are skipped and named. Many big booking sites block automated browsers, so the
  table shows what could be read, not the whole market.
- Prices are estimates of the moment they were checked. Opening hours are what the site says; call ahead on holidays.
- It reads at most 4 sites per comparison (`LIMIT_WEB_COMPARE_PAGES`) and runs at most 30 times an hour.

## Examples

- "Cheap flights from Lisbon to Madrid tomorrow": a table with operator, times, duration, price and source.
- "Good Thai restaurants near me that are open now": restaurants around your city with rating and opening hours.
- "Find a hotel in Vienna for next Friday, at most 120 EUR": places to stay within the budget.

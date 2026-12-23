---json
{
  "schema_version": "1.0",
  "version": "1.0.1",
  "builtin": false,
  "permanent": false,
  "author": "Elvin Ace",
  "name": "weather-report",
  "title": "Weather report",
  "summary": "The weather right now and the forecast for the coming days, for your city or any other place, from a weather service.",
  "description": "The weather report answers questions about the weather: what it is like right now, whether it will rain tomorrow, how warm the weekend gets, when the sun sets. It asks a weather service, for your city from the settings or for the place you name, and says which place and time the numbers are for. It never guesses.",
  "category": "travel",
  "triggers": {
    "keywords": [
      "weather"
    ],
    "patterns": [
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:what|how)(?:'s|’s|s| is| will)(?! an?\\b)\\b[^.!?\\n]{0,50}\\b(?:weather|forecast)\\b(?!\\s+(?:app|api|code|data|changes?|station))",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:tell|show|give|check|get|find|what)\\b[^.!?\\n]{0,30}\\bweather\\b(?!\\s+(?:app|api|code|website|widget|data|station|balloon|front))",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:is|will|does|should)\\s+(?:it|there)\\s+(?:be\\s+|going\\s+to\\s+|gonna\\s+|any\\s+|still\\s+)?(?:be\\s+|a\\s+|much\\s+)?(?:rain|snow|storm|hail|shower|thunder)",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:is|will)\\s+it\\s+(?:be\\s+|going\\s+to\\s+be\\s+)?(?:really\\s+|very\\s+|too\\s+)?(?:sunny|cloudy|windy|foggy|humid|hot|cold|warm|freezing|icy|wet)\\b",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?how\\s+(?:hot|cold|warm|windy|humid|wet|rainy)\\s+(?:is|will|does)\\s+(?:it|the\\s+weather)\\b",
      "\\b(?:chance|chances|probability)\\s+of\\s+(?:rain|snow|showers|storms?)\\b",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:do|should|will)\\s+(?:i|we)\\s+(?:need|take|bring|carry)\\s+(?:an?\\s+|my\\s+)?(?:umbrella|raincoat|jacket|coat|sunscreen)\\b",
      "^\\W{0,3}(?:the\\s+|current\\s+|local\\s+|today'?s\\s+|tomorrow'?s\\s+)?(?:weather|forecast)(?:\\s+(?:in|for|at|now|today|tomorrow|this|next|on|right)\\b[^.!?\\n]{0,50})?\\W{0,3}$",
      "^\\W{0,3}(?!.{0,32}\\b(?:i|love|like|nice|bad|good|great|this|that|my|about|remind|make|write|build|draw|does|an?|the)\\b)[^\\W\\d_][\\w' -]{1,30}\\s+weather(?:\\s+(?:now|today|tonight|tomorrow))?\\W{0,3}$",
      "^\\W{0,3}(?:(?:hey|ok|so|and)\\W{1,3})?(?:when|what\\s+time)\\b[^.!?\\n]{0,30}\\b(?:sunset|sunrise|sun\\s+(?:sets?|rises?|goes\\s+down|comes\\s+up|go\\s+down|come\\s+up))\\b"
    ],
    "intents": []
  },
  "inputs": {
    "type": "object",
    "properties": {
      "request": {
        "type": "string",
        "description": "The question in your own words",
        "minLength": 1,
        "maxLength": 2000
      },
      "place": {
        "type": "string",
        "description": "The place; your city when missing",
        "maxLength": 120
      },
      "when": {
        "type": "string",
        "description": "The day, e.g. tomorrow, this weekend, friday evening",
        "maxLength": 80
      },
      "units": {
        "type": "string",
        "description": "metric (°C, km/h) or imperial (°F, mph); what the place uses when missing",
        "enum": [
          "auto",
          "metric",
          "imperial"
        ]
      }
    },
    "required": [
      "request"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "answer": {
        "type": "string",
        "description": "The weather for the place and day asked about, with the source"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "text.fields",
    "weather.forecast"
  ],
  "procedure": [
    {
      "id": "ask",
      "title": "Work out the place and the day",
      "tool": "text.fields",
      "args": {
        "text": "{{context.user_text}}",
        "given": {
          "place": "{{input.place}}",
          "when": "{{input.when}}",
          "units": "{{input.units}}"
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
          "part": [
            "morning",
            "afternoon",
            "evening",
            "night"
          ],
          "time": [
            "right\\s+now",
            "now",
            "currently",
            "(?:the\\s+)?day\\s+after\\s+tomorrow",
            "tomorrow(?:\\s+<<part>>)?",
            "today",
            "tonight",
            "(?:this|next|on|the\\s+coming)\\s+(?:week-?end|week|<<part>>|<<day>>(?:\\s+<<part>>)?)",
            "(?:in\\s+)?(?:the\\s+)?next\\s+(?:few|couple\\s+of|\\d{1,2})\\s+days",
            "<<day>>(?:\\s+<<part>>)?",
            "(?:on\\s+)?(?:the\\s+)?\\d{1,2}(?:st|nd|rd|th)?\\s+(?:of\\s+)?<<month>>",
            "(?:on\\s+)?<<month>>\\s+\\d{1,2}(?:st|nd|rd|th)?"
          ],
          "no_place": [
            "the\\s+(?:next|coming|morning|afternoon|evening|night|weekend|week|moment|rest)",
            "my",
            "this",
            "next",
            "general",
            "detail",
            "celsius",
            "fahrenheit",
            "degrees",
            "me",
            "us",
            "it",
            "today",
            "tonight",
            "tomorrow",
            "now",
            "right\\s+now",
            "morning",
            "afternoon",
            "evening",
            "night",
            "(?:mon|tues|wednes|thurs|fri|satur|sun)day",
            "an?",
            "week",
            "weekend",
            "coming",
            "\\d+"
          ],
          "place": [
            "(?!<<no_place>>\\b)\\p{L}[\\p{L}'’.,& -]{1,60}?"
          ],
          "end": [
            "(?=\\s+(?:<<time>>|for|on|at|during|over|and|or|please|like|be|look|in\\s+(?:celsius|fahrenheit|the)|(?:is|will|going)\\s)\\b|\\s*[?!;:()]|\\s*\\.?\\s*$)"
          ]
        },
        "patterns": {
          "when": [
            "\\b(?P<when><<time>>)\\b"
          ],
          "place": [
            "\\b(?:in|at|for|near|around)\\s+(?P<place><<place>>)<<end>>",
            "^\\W*(?!(?:what|whats|how|hows|is|will|the|my|local|today|todays|tomorrow|tomorrows|current|show|tell|check|any|give|get|weekly|hourly|and|so|ok|okay|hey|hi|please|find)\\b)(?P<place>\\p{L}[\\p{L}' -]{1,40}?)\\s+(?:weather|forecast)\\b"
          ]
        },
        "choices": {
          "units": {
            "imperial": [
              "\\bfahrenheit\\b|\\bimperial\\b|\\bmph\\b"
            ],
            "metric": [
              "\\bcelsius\\b|\\bmetric\\b|\\bkm/?h\\b"
            ]
          }
        }
      },
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "weather",
      "title": "Ask the weather service",
      "tool": "weather.forecast",
      "args": {
        "place": "{{steps.ask.found.place|default:\"\"}}",
        "when": "{{steps.ask.found.when|default:\"\"}}",
        "units": "{{steps.ask.found.units|default:\"auto\"}}"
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
      "Only reads: nothing is stored or sent except the name of the place.",
      "Gives only numbers that the weather service sent, never a guess.",
      "For storms, floods and other dangers it points to the official warnings."
    ]
  },
  "limits": {
    "max_runtime_s": 40,
    "max_steps": 2,
    "max_calls_per_hour": 120
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "What is the weather right now in my city?",
      "expected": "The weather now in your city from the settings, with the time",
      "inputs": {
        "request": "What is the weather right now in my city?"
      }
    },
    {
      "prompt": "Will it rain in Oslo tomorrow?",
      "expected": "Yes or no with the chance of rain, then the temperatures",
      "inputs": {
        "request": "Will it rain in Oslo tomorrow?",
        "place": "Oslo",
        "when": "tomorrow"
      }
    },
    {
      "prompt": "What's the weather like in Goa this weekend?",
      "expected": "Saturday and Sunday in the region's main city, named in the answer",
      "inputs": {
        "request": "What's the weather like in Goa this weekend?",
        "place": "Goa",
        "when": "this weekend"
      }
    }
  ],
  "disclaimer": "Weather data by Open-Meteo.com. Forecasts are estimates; in dangerous weather follow the official warnings."
}
---
# Weather report

## What it is

A quick look at the weather: now and for the next days, for your own city or any other place. It asks a weather service
(Open-Meteo), so the numbers are real and fresh.

## When to use

Use it for questions about the weather: is it raining, do I need an umbrella, how warm does the weekend get, when does the
sun set. For the climate of a country over the year, just ask; that needs no weather service.

## How to use

Ask in your own words. Without a place, Elvin takes the city from **Settings → Location**. Without a day you get today. You
can add "in Fahrenheit" or "in Celsius"; otherwise it uses what is usual in that place.

## Instructions

- Answer the question first, in one sentence that names the place as in `place`: yes or no for "will it rain", a
  temperature for "how warm", the sky and the temperatures for "what is it like". Take the numbers from `asked_about`
  (the day asked about) or from `now` ("right now", "outside").
- Then one or two sentences with what matters for that question: sky, lowest and highest temperature, chance of rain, strong
  wind. For several days use a short list, one line per day.
- If `part` is there (morning, afternoon, evening, night), answer for that part of the day.
- Name the place as in `place`, and for "now" the local time in `now`. If the question named a region or a country, say that
  the numbers are for this city.
- If `yours` is true, say that it is the city from the settings only when the user could wonder which one it is.
- Use only the numbers that are there, with their units. Never add a day, a temperature or a warning that is not there.
- If the weather could not be read, say so and why. If the city is not known, ask in one short question which city it is
  about, and mention that it can be set under Settings → Location. Never guess.
- Never write a web address or a link: the source is named below the answer.

## Safety & limits

- Only the name of the place and its rounded position go to the weather service, nothing else about you.
- The forecast reaches 7 days ahead (`LIMIT_WEATHER_DAYS`). Further away, forecasts are not worth much.
- Forecasts are estimates. In dangerous weather follow the official warnings of your country.

## Examples

- "What is the weather right now in my city?": the weather now, with the time.
- "Will it rain in Oslo tomorrow?": yes or no, with the chance of rain.
- "What's the weather like in Goa this weekend?": Saturday and Sunday, for the region's main city.

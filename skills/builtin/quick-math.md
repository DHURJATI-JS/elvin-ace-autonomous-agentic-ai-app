---json
{
  "schema_version": "1.0",
  "version": "1.2.1",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "name": "quick-math",
  "title": "Quick math",
  "summary": "Exact answers to sums, percentages, roots, rounding, unit conversions, counting, and questions about whole numbers and weekdays. Worked out, never guessed.",
  "description": "Quick math works out what a language model only guesses: sums with brackets, percentages, powers and roots, rounding, conversions between units of length, weight, volume, area, time, speed, data, energy and temperature, how often a letter or word is in a text, whether a number is prime, even or divisible by another, its factors, and which weekday it is some days from another. The result comes at once, also while the AI model is busy or away.",
  "category": "education",
  "triggers": {
    "keywords": [
      "calculate",
      "percent of",
      "square root",
      "convert units"
    ],
    "patterns": [
      "\\b(?:calculate|work\\s+out)\\s+\\d",
      "\\d\\s*(?:%|percent)\\s+of\\s+\\d",
      "\\b(?:square|cube)\\s+root\\s+of\\s+\\d",
      "\\d\\s*(?:[*×÷]|x|times|plus|minus|divided\\s+by|multiplied\\s+by)\\s*\\d",
      "\\bround(?:ed)?\\s+\\d[\\d.,]*\\s+to\\b",
      "\\bhow\\s+many\\s+\\w{1,12}\\s+(?:are|is|in)\\s+\\d",
      "\\bcount\\s+the\\s+\\w{1,12}['’]?s?\\s+in\\b",
      "\\b(?:is|if)\\s+\\d[\\d,]*\\s+(?:is\\s+)?(?:an?\\s+)?(?:prime|composite|even|odd|divisible|multiple|perfect)\\b"
    ],
    "intents": []
  },
  "routing": {
    "intents": [
      {
        "intent": "math",
        "about": "sums, percentages, discounts, unit conversions, counting, whole numbers and weekdays",
        "rank": 345,
        "patterns": [
          "(?<![\\w.:/-])\\d[\\d.,]*\\)?\\s*(?:[+*×÷^]|(?:x|times|plus|minus|divided\\s+by|multiplied\\s+by|to\\s+the\\s+power)\\b)\\s*\\(?[$€£₹]?\\d|\\d\\)?\\s[-−/]\\s\\(?[$€£₹]?\\d",
          "^\\W*<<ask>>\\(?[$€£₹]?\\d[\\d.,]*\\)?\\s*[-−/]\\s*\\(?\\d|^\\W*\\([\\d .,+*/×÷^()−-]{3,}\\W*$",
          "\\d\\s*(?:%|percent\\b|per\\s+cent\\b)\\s+of\\b",
          "\\b(?:square|cube)\\s+root\\s+of\\b|√\\s*\\d|\\bsqrt\\b|\\d\\s*!\\s*\\W*$|\\d\\s+(?:squared|cubed)\\b",
          "\\bround(?:ed)?\\s+\\d",
          "\\d\\s*<<units>>\\s+(?:in|to|into|as)\\s+(?:degrees?\\s+)?<<units>>\\b",
          "\\bhow\\s+many\\s+<<units>>\\s+(?:is|are|in|make)\\b[^?\\n]{0,20}\\d",
          "\\b(?:half|a\\s+third|a\\s+quarter)\\s+of\\s+\\d",
          "\\b(?:count\\s+the|how\\s+many|how\\s+often)\\b[^?\\n]{0,40}\\b(?:letters?|words?|characters?)\\b",
          "\\b(?:count\\s+the|how\\s+many)\\s+['\\\"“‘]?\\p{L}['’\\\"”]?s?\\s+(?:are\\s+)?(?:there\\s+)?in\\b",
          "\\b(?:is|are|if|whether)\\s+\\d[\\d,]*\\s+(?:is\\s+)?(?:an?\\s+)?(?:prime|composite|even|odd|divisible\\s+by|multiple\\s+of|perfect\\s+square|square\\s+number)\\b",
          "\\b(?:factors?|divisors?|factori[sz]ation)\\s+of\\s+\\d|\\bprimes?(?:\\s+numbers?)?\\s+(?:up\\s+to|below|under|less\\s+than)\\s+\\d",
          "\\b(?:gcd|hcf|lcm|(?:greatest|highest)\\s+common\\s+(?:divisor|factor|denominator)|(?:least|lowest|smallest)\\s+common\\s+multiple)\\s+(?:of|for)\\s+\\d",
          "^(?=[^\\n]*\\b(?:what|which)\\s+(?:day|weekday)\\b)(?=[^\\n]*\\b(?:\\d{1,6}|<<number_word>>)\\s+(?:days?|weeks?)\\b)[^\\n]*\\b(?:today\\s+is|it(?:['’]?s|\\s+is)|from|after|before)\\s+(?:a\\s+)?<<weekday>>\\b",
          "^[^\\d%$€£₹¥\\n]{2,60}?\\b(?:costs?|is|was|for|at)\\s+[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?\\b[\\s,;.]*(?:and|but|with|now)?\\s*(?:it\\s+)?(?:is|has|gets?|comes\\s+with)?\\s*(?:now\\s+)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|cheaper)[\\s,;.!]*(?:what(?:['’]?s|\\s+is|\\s+will|\\s+do)|how\\s+much)\\b[^?\\d%\\n]{0,60}\\b(?:price|cost|costs|pay|be|is\\s+it|now|total)\\b[^?\\d%\\n]{0,30}\\W*$",
          "^\\W*(?:<<ask>>)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|tip)\\s+(?:(?:of|on|for|from)\\s+)?(?:an?\\s+)?[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?(?:\\s+bill)?\\W*$"
        ],
        "unless": [
          "```|\\b(?:code|function|script|program|python|javascript|sql|regex|css|html|proof|prove|essay|story|spreadsheet|excel)\\b"
        ],
        "examples": [
          "what is 17 times 23?",
          "how many km are 5 miles?",
          "count the r's in 'strawberry'",
          "is 97 a prime number?"
        ],
        "tools": [
          "math.calculate",
          "math.convert",
          "math.count",
          "math.facts"
        ],
        "request_if": [
          "^(?!\\W*\\+?\\d{1,4}\\s?[-−/.]\\s?\\d{1,4}(?:\\s?[-−/.]\\s?\\d{1,4})?\\W*$)[\\s\\\"'“‘¿¡]*(?:<<ask>>)?(?:[(\\d√$€£₹-]|the square root of|square root of|the cube root of|cube root of|half of|a quarter of|a third of|sqrt)(?:[\\d .,+*/×÷^()%$€£₹²³√!−-]|times|plus|minus|divided by|multiplied by|multiplied with|percent|per cent|of|squared|cubed|to the power|mod|x|pi|sqrt|square root){1,120}[\\s?=.!]*$",
          "^\\W*(?:<<ask>>)?(?:round(?:ed)?\\s+\\d[\\d.,]*\\s+to\\s+(?:the\\s+nearest\\s+\\w+(?:\\s+number)?|\\w+\\s+(?:decimals?|digits?|places?)(?:\\s+places?)?(?:\\s+after\\s+the\\s+(?:point|comma))?))\\W*$",
          "^\\W*(?:<<ask>>)?(?:convert\\s+)?(?:\\d[\\d.,]*)\\s*(?:degrees?\\s+)?(?:<<units>>)\\s+(?:in|to|into|as)\\s+(?:degrees?\\s+)?(?:<<units>>)\\W*$|^\\W*(?:and\\s+)?how\\s+many\\s+(?:<<units>>)\\s+(?:is|are|in|are\\s+in|is\\s+in|are\\s+there\\s+in|make)\\s+(?:\\d[\\d.,]*)\\s*(?:<<units>>)\\W*$",
          "^\\W*(?:<<ask>>)?(?:count\\s+(?:the\\s+)?(?:number\\s+of\\s+)?|how\\s+(?:many|often)\\s+(?:times\\s+)?(?:does\\s+|do\\s+|is\\s+|are\\s+)?)(?:the\\s+)?(?:letter\\s+)?[\"'“”‘’]?(?:\\p{L})[\"'“”‘’]?(?:['’]?s)?\\s+(?:are\\s+|is\\s+|appears?\\s+|occurs?\\s+)?(?:there\\s+)?in\\s+(?:the\\s+)?(?:word\\s+|name\\s+)?[\"'“”‘’]?(?:[^\"'“”‘’?\\n]{1,200})[\"'“”‘’]?\\W*$",
          "^\\W*(?:<<ask>>)?(?:count\\s+the|how\\s+many)\\s+(?:words|letters|characters)\\s+(?:are\\s+|does\\s+|do\\s+)?(?:there\\s+)?(?:in\\s+)?(?:the\\s+)?(?:following\\s+)?(?:sentence|text|phrase|paragraph|title|word)?\\s*:?\\s*[\"'“”‘’](?:[^\\n]{1,4000})[\"'“”‘’]\\W*(?:have|has|contain)?\\W*$",
          "^[^\\d\\n(√]{0,30}(?:\\(?\\d[\\d .,+*/×÷^()%]*)[?=]\\W*$",
          "^\\W*(?:<<ask>>)?(?:is|if|whether)\\s+\\d[\\d,]*\\s+(?:is\\s+)?(?:an?\\s+)?(?:prime|composite|even|odd|divisible\\s+by\\s+\\d[\\d,]*|multiple\\s+of\\s+\\d[\\d,]*|perfect\\s+square|square\\s+number)(?:\\s+number)?\\W*$|^\\W*(?:<<ask>>|list\\s+)?(?:all\\s+)?(?:the\\s+)?(?:(?:prime\\s+)?(?:factors?|divisors?|factori[sz]ation)\\s+of|primes?(?:\\s+numbers?)?\\s+(?:up\\s+to|below|under|less\\s+than))\\s+\\d[\\d,]*\\W*$|^\\W*(?:<<ask>>)?(?:the\\s+)?(?:gcd|hcf|lcm|(?:greatest|highest)\\s+common\\s+(?:divisor|factor|denominator)|(?:least|lowest|smallest)\\s+common\\s+multiple)\\s+(?:of|for)\\s+\\d[\\d\\s,]*(?:and\\s+\\d+\\s*)?\\W*$|^\\W*(?:if\\s+)?(?:today\\s+is|today['’]?s|it['’]?s|it\\s+is)\\s+(?:a\\s+)?<<weekday>>\\b[\\s,.;:]*(?:today[\\s,.;:]*)?(?:and\\s+|so\\s+|then\\s+)?(?:what|which)\\s+(?:day|weekday)\\b[^\\d\\n]{0,60}?(?:\\d{1,6}|<<number_word>>)\\s+(?:days?|weeks?)\\b[^\\n]{0,20}$|^\\W*(?:what|which)\\s+(?:day|weekday)\\b[^\\d\\n]{0,40}?(?:\\d{1,6}|<<number_word>>)\\s+(?:days?|weeks?)\\s+(?:from|after|before)\\s+(?:a\\s+)?<<weekday>>\\W*$",
          "^[^\\d%$€£₹¥\\n]{2,60}?\\b(?:costs?|is|was|for|at)\\s+[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?\\b[\\s,;.]*(?:and|but|with|now)?\\s*(?:it\\s+)?(?:is|has|gets?|comes\\s+with)?\\s*(?:now\\s+)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|cheaper)[\\s,;.!]*(?:what(?:['’]?s|\\s+is|\\s+will|\\s+do)|how\\s+much)\\b[^?\\d%\\n]{0,60}\\b(?:price|cost|costs|pay|be|is\\s+it|now|total)\\b[^?\\d%\\n]{0,30}\\W*$|^\\W*(?:<<ask>>)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|tip)\\s+(?:(?:of|on|for|from)\\s+)?(?:an?\\s+)?[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?(?:\\s+bill)?\\W*$"
        ],
        "direct": {
          "with": [
            "document", "price", "cost"
          ],
          "unless": [
            "\\b(?:and|then)\\s+(?:also\\s+)?(?:save|send|add|make|tell|remind|write|create|put|note|show)\\b",
            "\\b(?:documents?|docs?|files?|slides?|write|create|draft)\\b"
          ]
        }
      }
    ],
    "steps": [
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^\\W*(?:<<ask>>)?(?:convert\\s+)?(?P<value>\\d[\\d.,]*)\\s*(?:degrees?\\s+)?(?P<unit><<units>>)\\s+(?:in|to|into|as)\\s+(?:degrees?\\s+)?(?P<to><<units>>)\\W*$"
        ],
        "tool": "math.convert",
        "args": {
          "value": "{{found.value}}",
          "unit": "{{found.unit}}",
          "to": "{{found.to}}"
        },
        "why": "convert it exactly",
        "rank": 240
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^\\W*(?:and\\s+)?how\\s+many\\s+(?P<to><<units>>)\\s+(?:is|are|in|are\\s+in|is\\s+in|are\\s+there\\s+in|make)\\s+(?P<value>\\d[\\d.,]*)\\s*(?P<unit><<units>>)\\W*$"
        ],
        "tool": "math.convert",
        "args": {
          "value": "{{found.value}}",
          "unit": "{{found.unit}}",
          "to": "{{found.to}}"
        },
        "why": "convert it exactly",
        "rank": 241
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^\\W*(?:<<ask>>)?(?P<sum>round(?:ed)?\\s+\\d[\\d.,]*\\s+to\\s+(?:the\\s+nearest\\s+\\w+(?:\\s+number)?|\\w+\\s+(?:decimals?|digits?|places?)(?:\\s+places?)?(?:\\s+after\\s+the\\s+(?:point|comma))?))\\W*$"
        ],
        "tool": "math.calculate",
        "args": {
          "expression": "{{found.sum|trim}}"
        },
        "why": "round it exactly",
        "rank": 242
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^(?!\\W*\\+?\\d{1,4}\\s?[-−/.]\\s?\\d{1,4}(?:\\s?[-−/.]\\s?\\d{1,4})?\\W*$)[\\s\\\"'“‘¿¡]*(?:<<ask>>)?(?P<sum>(?:[(\\d√$€£₹-]|the square root of|square root of|the cube root of|cube root of|half of|a quarter of|a third of|sqrt)(?:[\\d .,+*/×÷^()%$€£₹²³√!−-]|times|plus|minus|divided by|multiplied by|multiplied with|percent|per cent|of|squared|cubed|to the power|mod|x|pi|sqrt|square root){1,120})[\\s?=.!]*$",
          "\\d\\)?\\s*(?:[+*/×÷^%²³!]|(?:x|times|plus|minus|divided|multiplied|percent|per\\s+cent|squared|cubed|to\\s+the\\s+power|mod)\\b)|\\d\\)?\\s*[−-]\\s*[\\d(]|\\b(?:root|half|quarter|third)\\s+of\\b|\\bsqrt\\b|√"
        ],
        "tool": "math.calculate",
        "args": {
          "expression": "{{found.sum|trim}}"
        },
        "why": "work it out exactly",
        "rank": 243
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^\\W*(?:<<ask>>)?(?:count\\s+(?:the\\s+)?(?:number\\s+of\\s+)?|how\\s+(?:many|often)\\s+(?:times\\s+)?(?:does\\s+|do\\s+|is\\s+|are\\s+)?)(?:the\\s+)?(?:letter\\s+)?[\"'“”‘’]?(?P<what>\\p{L})[\"'“”‘’]?(?:['’]?s)?\\s+(?:are\\s+|is\\s+|appears?\\s+|occurs?\\s+)?(?:there\\s+)?in\\s+(?:the\\s+)?(?:word\\s+|name\\s+)?[\"'“”‘’]?(?P<text>[^\"'“”‘’?\\n]{1,200})[\"'“”‘’]?\\W*$"
        ],
        "tool": "math.count",
        "args": {
          "text": "{{found.text|trim}}",
          "what": "{{found.what}}"
        },
        "why": "count it",
        "rank": 244
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^\\W*(?:<<ask>>)?(?:count\\s+the|how\\s+many)\\s+(?:words|letters|characters)\\s+(?:are\\s+|does\\s+|do\\s+)?(?:there\\s+)?(?:in\\s+)?(?:the\\s+)?(?:following\\s+)?(?:sentence|text|phrase|paragraph|title|word)?\\s*:?\\s*[\"'“”‘’](?P<text>[^\\n]{1,4000})[\"'“”‘’]\\W*(?:have|has|contain)?\\W*$"
        ],
        "tool": "math.count",
        "args": {
          "text": "{{found.text}}"
        },
        "why": "count it",
        "rank": 245
      },
      {
        "intent": "math",
        "unless_planned": [
          "math.calculate",
          "math.convert",
          "math.count"
        ],
        "find": [
          "^[^\\d\\n(√]{0,30}(?P<sum>\\(?\\d[\\d .,+*/×÷^()%]*)[?=]\\W*$",
          "[*×÷^%+]\\s*\\(?\\d"
        ],
        "tool": "math.calculate",
        "args": {
          "expression": "{{found.sum|trim}}"
        },
        "why": "work it out exactly",
        "rank": 246
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:<<ask>>)?(?:is|if|whether)\\s+\\d[\\d,]*\\s+(?:is\\s+)?(?:an?\\s+)?(?:prime|composite|even|odd|divisible\\s+by\\s+\\d[\\d,]*|multiple\\s+of\\s+\\d[\\d,]*|perfect\\s+square|square\\s+number)(?:\\s+number)?\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 230
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:<<ask>>|list\\s+)?(?:all\\s+)?(?:the\\s+)?(?:(?:prime\\s+)?(?:factors?|divisors?|factori[sz]ation)\\s+of|primes?(?:\\s+numbers?)?\\s+(?:up\\s+to|below|under|less\\s+than))\\s+\\d[\\d,]*\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 231
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:<<ask>>)?(?:the\\s+)?(?:gcd|hcf|lcm|(?:greatest|highest)\\s+common\\s+(?:divisor|factor|denominator)|(?:least|lowest|smallest)\\s+common\\s+multiple)\\s+(?:of|for)\\s+\\d[\\d\\s,]*(?:and\\s+\\d+\\s*)?\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 232
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:if\\s+)?(?:today\\s+is|today['’]?s|it['’]?s|it\\s+is)\\s+(?:a\\s+)?<<weekday>>\\b[\\s,.;:]*(?:today[\\s,.;:]*)?(?:and\\s+|so\\s+|then\\s+)?(?:what|which)\\s+(?:day|weekday)\\b[^\\d\\n]{0,60}?(?:\\d{1,6}|<<number_word>>)\\s+(?:days?|weeks?)\\b[^\\n]{0,20}$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 233
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:what|which)\\s+(?:day|weekday)\\b[^\\d\\n]{0,40}?(?:\\d{1,6}|<<number_word>>)\\s+(?:days?|weeks?)\\s+(?:from|after|before)\\s+(?:a\\s+)?<<weekday>>\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 234
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^[^\\d%$€£₹¥\\n]{2,60}?\\b(?:costs?|is|was|for|at)\\s+[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?\\b[\\s,;.]*(?:and|but|with|now)?\\s*(?:it\\s+)?(?:is|has|gets?|comes\\s+with)?\\s*(?:now\\s+)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|cheaper)[\\s,;.!]*(?:what(?:['’]?s|\\s+is|\\s+will|\\s+do)|how\\s+much)\\b[^?\\d%\\n]{0,60}\\b(?:price|cost|costs|pay|be|is\\s+it|now|total)\\b[^?\\d%\\n]{0,30}\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 235
      },
      {
        "intent": "math",
        "unless_planned": ["*"],
        "find": [
          "^\\W*(?:<<ask>>)?(?:an?\\s+)?\\d{1,3}(?:\\.\\d+)?\\s*(?:%|percent)\\s*(?:off|discount|tip)\\s+(?:(?:of|on|for|from)\\s+)?(?:an?\\s+)?[$€£₹¥]?\\s*\\d[\\d,.]*\\s*(?:<<money>>)?(?:\\s+bill)?\\W*$"
        ],
        "tool": "math.facts",
        "args": {"question": "{{request|cut:300}}"},
        "why": "work it out exactly",
        "rank": 236
      }
    ],
    "labels": {
      "math.calculate": "Working it out…",
      "math.convert": "Converting {unit} to {to}…",
      "math.count": "Counting…",
      "math.facts": "Working it out…"
    },
    "answers": [
      "math.calculate",
      "math.convert",
      "math.count",
      "math.facts"
    ],
    "words": {
      "weekday": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
      "money": ["dollars?", "euros?", "pounds?", "rupees?", "usd", "eur", "gbp", "inr"],
      "number_word": ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"],
      "ask": [
        "(?:please\\s+)?(?:(?:can|could)\\s+you\\s+)?(?:what(?:'s|’s|\\s+is|\\s+are|\\s+does)?|whats|how\\s+much\\s+(?:is|are)|calculate|compute|work\\s+out|solve|evaluate|tell\\s+me|give\\s+me)\\s+"
      ],
      "units": [
        "kilomet(?:er|re)s?",
        "centimet(?:er|re)s?",
        "millimet(?:er|re)s?",
        "met(?:er|re)s?",
        "kms?",
        "cm",
        "mm",
        "m",
        "miles?",
        "mi",
        "yards?",
        "yd",
        "feet",
        "foot",
        "ft",
        "inch(?:es)?",
        "in",
        "kilograms?",
        "kilos?",
        "kgs?",
        "grams?",
        "g",
        "mg",
        "milligrams?",
        "tonnes?",
        "pounds?",
        "lbs?",
        "ounces?",
        "oz",
        "stones?",
        "millilit(?:er|re)s?",
        "ml",
        "lit(?:er|re)s?",
        "l",
        "cups?",
        "tablespoons?",
        "tbsp",
        "teaspoons?",
        "tsp",
        "pints?",
        "quarts?",
        "gallons?",
        "fl oz",
        "fluid ounces?",
        "hectares?",
        "acres?",
        "sqm",
        "sq ft",
        "square (?:feet|miles?|met(?:er|re)s?|kilomet(?:er|re)s?)",
        "m2",
        "km2",
        "m²",
        "km²",
        "ft2",
        "ft²",
        "seconds?",
        "minutes?",
        "hours?",
        "days?",
        "weeks?",
        "km/h",
        "kmh",
        "kph",
        "mph",
        "m/s",
        "knots?",
        "bytes?",
        "[kmgt]i?b",
        "(?:kilo|mega|giga|tera)bytes?",
        "joules?",
        "kj",
        "kcal",
        "calories",
        "kwh",
        "°?c",
        "°?f",
        "celsius",
        "fahrenheit",
        "kelvin"
      ]
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "expression": {
        "type": "string",
        "description": "The sum, e.g. 15% of 240 or (3 + 4) * 5",
        "minLength": 1,
        "maxLength": 300
      }
    },
    "required": [
      "expression"
    ],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "message": {
        "type": "string",
        "description": "The sum with its result"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "math.calculate",
    "math.convert",
    "math.count",
    "math.facts"
  ],
  "procedure": [
    {
      "id": "work",
      "title": "Work it out",
      "tool": "math.calculate",
      "args": {
        "expression": "{{input.expression}}"
      },
      "on_fail": "abort",
      "confirm": false
    }
  ],
  "safety": {
    "risk": "low",
    "confirm_actions": [],
    "requires_password": false,
    "network": "none",
    "boundaries": [
      "Only reads the numbers and the text in your message.",
      "Says so when something is not a plain sum, instead of guessing.",
      "Does not convert currencies: their rates change every day."
    ]
  },
  "limits": {
    "max_runtime_s": 10,
    "max_steps": 1,
    "max_calls_per_hour": 600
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
      "prompt": "What is 17 times 23?",
      "expected": "17 × 23 = 391",
      "inputs": {
        "expression": "17 times 23"
      }
    },
    {
      "prompt": "What is 15% of 240?",
      "expected": "15% of 240 = 36",
      "inputs": {
        "expression": "15% of 240"
      }
    }
  ],
  "disclaimer": "Results are exact up to the digits shown; check figures for tax, medicine or building plans with a second source."
}
---
# Quick math

## What it is

Sums, percentages, unit conversions, counting, and questions about whole numbers and weekdays, worked out exactly and
answered at once.

## When to use

For any plain calculation or conversion, and for counting letters or words. Not for word problems that need thinking first,
statistics of a file (Excel analyst) or share prices (Market analyst).

## How to use

Just ask: "17 times 23", "15% of 240", "240 + 19%", "square root of 144", "round 3.14159 to two decimals", "5 miles in km",
"how many r's are in strawberry", "is 97 a prime number", "factors of 84", "25% off $40", "if today is Wednesday, what day is it in 10
days". The answer is the sum with its result.

## Safety & limits

- Nothing leaves the PC and nothing is saved.
- When a sum cannot be read, it says so and does not guess.
- No currencies: their rates change every day.

## Examples

- "What is 17 times 23?" → 17 × 23 = 391
- "How many km are 5 miles?" → 5 mi ≈ 8.0467 km
- "Count the r's in 'strawberry'" → The letter “r” appears 3 times in “strawberry”.
- "Is 91 a prime number?" → No, 91 is not a prime number: 91 = 7 × 13.

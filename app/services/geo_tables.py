"""Static, offline lookup tables for location and currency (no personal data: every country is listed).

* ``WINDOWS_TZ``: Windows time-zone key name -> IANA zone (CLDR ``windowsZones``, territory "001").
* ``COUNTRY_CURRENCY``: ISO 3166-1 alpha-2 -> ISO 4217 currency in everyday use.
* ``COUNTRY_INDEX``: ISO country -> (canonical market symbol, display name, Yahoo symbol) of the main stock index.
* ``COUNTRY_ALIASES``: everyday country names that differ from the tz database's ``iso3166.tab`` names.

The full country list and the time zone -> country table come from the ``tzdata`` package at runtime
(``zone.tab`` / ``iso3166.tab``), see :mod:`app.services.location`.
"""

from __future__ import annotations

WINDOWS_TZ: dict[str, str] = {
    "Dateline Standard Time": "Etc/GMT+12", "UTC-11": "Etc/GMT+11", "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu", "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage", "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana", "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles", "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan", "Mountain Standard Time": "America/Denver",
    "Yukon Standard Time": "America/Whitehorse", "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago", "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City", "Canada Central Standard Time": "America/Regina",
    "SA Pacific Standard Time": "America/Bogota", "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York", "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana", "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk", "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax", "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba", "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago", "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina", "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne", "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "Greenland Standard Time": "America/Nuuk", "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas", "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia", "UTC-02": "Etc/GMT+2", "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde", "UTC": "Etc/UTC", "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik", "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca", "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest", "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw", "W. Central Africa Standard Time": "Africa/Lagos",
    "Jordan Standard Time": "Asia/Amman", "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut", "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau", "Syria Standard Time": "Asia/Damascus",
    "West Bank Standard Time": "Asia/Hebron", "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kyiv", "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba", "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum", "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek", "Arabic Standard Time": "Asia/Baghdad",
    "Turkey Standard Time": "Europe/Istanbul", "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk", "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi", "Volgograd Standard Time": "Europe/Volgograd",
    "Iran Standard Time": "Asia/Tehran", "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan", "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara", "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov", "Georgian Standard Time": "Asia/Tbilisi",
    "Caucasus Standard Time": "Asia/Yerevan", "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent", "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi", "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "India Standard Time": "Asia/Kolkata", "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu", "Central Asia Standard Time": "Asia/Bishkek",
    "Bangladesh Standard Time": "Asia/Dhaka", "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Yangon", "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul", "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk", "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk", "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk", "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth", "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar", "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita", "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang", "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk", "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin", "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney", "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart", "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe", "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk", "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk", "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal", "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland", "UTC+12": "Etc/GMT-12", "Fiji Standard Time": "Pacific/Fiji",
    "Chatham Islands Standard Time": "Pacific/Chatham", "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu", "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
}


def _expand(groups: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for currency, countries in groups.items():
        for cc in countries.split():
            out[cc] = currency
    return out


#: Shared currencies first, then one country each (EUR includes Croatia since 2023 and Bulgaria since 2026).
COUNTRY_CURRENCY: dict[str, str] = _expand({
    "EUR": "AD AT BE BG CY DE EE ES FI FR GR HR IE IT LT LU LV MC ME MT NL PT SI SK SM VA XK AX BL GF GP MF MQ PM "
           "RE YT TF",
    "USD": "US AS BQ EC FM GU IO MH MP PR PW SV TC TL UM VG VI PA ZW",
    "XOF": "BJ BF CI GW ML NE SN TG", "XAF": "CM CF TD CG GQ GA", "XCD": "AG DM GD KN LC VC AI MS",
    "AUD": "AU CX CC HM KI NR NF TV", "NZD": "NZ CK NU PN TK", "GBP": "GB GG IM JE GS", "DKK": "DK FO GL",
    "NOK": "NO SJ BV", "CHF": "CH LI", "MAD": "MA EH", "XPF": "PF NC WF", "ANG": "CW SX", "ILS": "IL PS",
})


def _pairs(text: str) -> dict[str, str]:
    return dict(pair.split(":") for pair in text.split())  # type: ignore[misc]


COUNTRY_CURRENCY.update(_pairs(
    "AE:AED AF:AFN AL:ALL AM:AMD AO:AOA AR:ARS AW:AWG AZ:AZN BA:BAM BB:BBD BD:BDT BH:BHD BI:BIF BM:BMD BN:BND "
    "BO:BOB BR:BRL BS:BSD BT:BTN BW:BWP BY:BYN BZ:BZD CA:CAD CD:CDF CL:CLP CN:CNY CO:COP CR:CRC CU:CUP CV:CVE "
    "CZ:CZK DJ:DJF DO:DOP DZ:DZD EG:EGP ER:ERN ET:ETB FJ:FJD FK:FKP GE:GEL GH:GHS GI:GIP GM:GMD GN:GNF GT:GTQ "
    "GY:GYD HK:HKD HN:HNL HT:HTG HU:HUF ID:IDR IN:INR IQ:IQD IR:IRR IS:ISK JM:JMD JO:JOD JP:JPY KE:KES KG:KGS "
    "KH:KHR KM:KMF KP:KPW KR:KRW KW:KWD KY:KYD KZ:KZT LA:LAK LB:LBP LK:LKR LR:LRD LS:LSL LY:LYD MD:MDL MG:MGA "
    "MK:MKD MM:MMK MN:MNT MO:MOP MR:MRU MU:MUR MV:MVR MW:MWK MX:MXN MY:MYR MZ:MZN NA:NAD NG:NGN NI:NIO NP:NPR "
    "OM:OMR PE:PEN PG:PGK PH:PHP PK:PKR PL:PLN PY:PYG QA:QAR RO:RON RS:RSD RU:RUB RW:RWF SA:SAR SB:SBD SC:SCR "
    "SD:SDG SE:SEK SG:SGD SH:SHP SL:SLE SO:SOS SR:SRD SS:SSP ST:STN SY:SYP SZ:SZL TH:THB TJ:TJS TM:TMT TN:TND "
    "TO:TOP TR:TRY TT:TTD TW:TWD TZ:TZS UA:UAH UG:UGX UY:UYU UZ:UZS VE:VES VN:VND VU:VUV WS:WST YE:YER ZA:ZAR "
    "ZM:ZMW"
))

#: Main stock index per country: (canonical symbol used for the cache, display name, Yahoo Finance symbol).
COUNTRY_INDEX: dict[str, tuple[str, str, str]] = {
    "US": ("^spx", "S&P 500", "^GSPC"), "GB": ("^ukx", "FTSE 100", "^FTSE"), "DE": ("^dax", "DAX", "^GDAXI"),
    "FR": ("^cac", "CAC 40", "^FCHI"), "JP": ("^nkx", "Nikkei 225", "^N225"), "HK": ("^hsi", "Hang Seng", "^HSI"),
    "CN": ("^shc", "SSE Composite", "000001.SS"), "IN": ("^nsei", "NIFTY 50", "^NSEI"),
    "KR": ("^kospi", "KOSPI", "^KS11"), "TW": ("^twii", "TAIEX", "^TWII"), "SG": ("^sti", "Straits Times", "^STI"),
    "AU": ("^axjo", "S&P/ASX 200", "^AXJO"), "NZ": ("^nz50", "S&P/NZX 50", "^NZ50"),
    "CA": ("^tsx", "S&P/TSX Composite", "^GSPTSE"), "BR": ("^bvsp", "Bovespa", "^BVSP"),
    "MX": ("^mxx", "S&P/BMV IPC", "^MXX"), "AR": ("^merv", "MERVAL", "^MERV"), "ES": ("^ibex", "IBEX 35", "^IBEX"),
    "IT": ("^ftmib", "FTSE MIB", "FTSEMIB.MI"), "NL": ("^aex", "AEX", "^AEX"), "CH": ("^smi", "SMI", "^SSMI"),
    "SE": ("^omxs", "OMX Stockholm 30", "^OMX"), "BE": ("^bel20", "BEL 20", "^BFX"), "AT": ("^atx", "ATX", "^ATX"),
    "ID": ("^jkse", "IDX Composite", "^JKSE"), "MY": ("^klse", "FTSE Bursa Malaysia KLCI", "^KLSE"),
    "TH": ("^set", "SET Index", "^SET.BK"), "PH": ("^psei", "PSEi", "PSEI.PS"), "IL": ("^ta35", "TA-35", "TA35.TA"),
    "TR": ("^xu100", "BIST 100", "XU100.IS"), "SA": ("^tasi", "Tadawul All Share", "^TASI.SR"),
    "EG": ("^egx30", "EGX 30", "^CASE30"), "ZA": ("^jalsh", "JSE All Share", "^J203.JO"),
    "NO": ("^obx", "OBX", "OBX.OL"), "DK": ("^omxc25", "OMX Copenhagen 25", "^OMXC25"),
    "FI": ("^omxh25", "OMX Helsinki 25", "^OMXH25"), "IE": ("^iseq", "ISEQ All Share", "^ISEQ"),
    "PT": ("^psi", "PSI", "PSI20.LS"), "PL": ("^wig20", "WIG 20", "WIG20.WA"),
    "GR": ("^athex", "Athens General", "GD.AT"),
    "VN": ("^vnindex", "VN-Index", "^VNINDEX.VN"),
}
#: Checked against the data source (Yahoo) on 2026-12-18; countries whose main index it does not serve are left
#: out (their local market shows the currency only) - add them here when a working symbol is known.

#: Everyday names -> ISO code (lower-case keys), on top of the tz database's own names.
COUNTRY_ALIASES: dict[str, str] = {
    "usa": "US", "u.s.": "US", "u.s.a.": "US", "united states": "US", "united states of america": "US",
    "america": "US", "uk": "GB", "u.k.": "GB", "united kingdom": "GB", "great britain": "GB", "britain": "GB",
    "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB", "russia": "RU", "south korea": "KR",
    "korea": "KR", "north korea": "KP", "iran": "IR", "syria": "SY", "vietnam": "VN", "viet nam": "VN", "laos": "LA",
    "taiwan": "TW", "bolivia": "BO", "venezuela": "VE", "tanzania": "TZ", "moldova": "MD", "czechia": "CZ",
    "czech republic": "CZ", "the netherlands": "NL", "holland": "NL", "uae": "AE", "the uae": "AE",
    "emirates": "AE", "ivory coast": "CI", "cote d'ivoire": "CI", "turkiye": "TR", "türkiye": "TR",
    "macedonia": "MK", "north macedonia": "MK", "brunei": "BN", "micronesia": "FM", "palestine": "PS",
    "vatican": "VA", "hong kong": "HK", "macau": "MO", "macao": "MO", "burma": "MM", "myanmar": "MM",
    "eswatini": "SZ", "swaziland": "SZ", "congo": "CG", "dr congo": "CD", "drc": "CD",
    "democratic republic of the congo": "CD", "the philippines": "PH", "kyrgyzstan": "KG", "cape verde": "CV",
    "east timor": "TL", "timor-leste": "TL", "bosnia": "BA", "bosnia and herzegovina": "BA", "trinidad": "TT",
    "saint lucia": "LC", "st lucia": "LC", "the bahamas": "BS", "the gambia": "GM", "gambia": "GM",
}

"""Built-in ad & tracker host list for the built-in browser.

Requests whose host equals one of these names, or is a sub-domain of one, are blocked (both by the Playwright
route handler and by the SSRF proxy). The list is deliberately conservative: it blocks ad servers, ad exchanges,
analytics beacons and cross-site trackers, but never the first-party domains of popular sites (so log-ins, shops
and GitHub keep working). ``BROWSER_EXTRA_BLOCK_HOSTS`` (comma separated, env) adds more hosts.
"""

from __future__ import annotations

from functools import lru_cache

from app.core.config import env

AD_TRACKER_HOSTS: frozenset[str] = frozenset({
    # Google ads / analytics
    "doubleclick.net", "googlesyndication.com", "googleadservices.com", "google-analytics.com",
    "googletagmanager.com", "googletagservices.com", "adservice.google.com", "pagead2.googlesyndication.com",
    "imasdk.googleapis.com", "app-measurement.com",
    # big ad exchanges / SSPs / DSPs
    "adnxs.com", "adsrvr.org", "advertising.com", "amazon-adsystem.com", "taboola.com", "outbrain.com",
    "criteo.com", "criteo.net", "rubiconproject.com", "pubmatic.com", "openx.net", "casalemedia.com",
    "indexww.com", "adform.net", "smartadserver.com", "bidswitch.net", "33across.com", "media.net",
    "yieldmo.com", "sharethrough.com", "teads.tv", "lijit.com", "sovrn.com", "contextweb.com",
    "spotxchange.com", "spotx.tv", "tremorhub.com", "serving-sys.com", "flashtalking.com", "adroll.com",
    "revcontent.com", "mgid.com", "zedo.com", "propellerads.com", "popads.net", "popcash.net",
    "adcolony.com", "adsafeprotected.com", "moatads.com", "doubleverify.com", "everesttech.net",
    "adtechus.com", "ads.yahoo.com", "analytics.yahoo.com", "gemini.yahoo.com", "adition.com",
    "smaato.net", "inmobi.com", "unityads.unity3d.com", "applovin.com", "vungle.com", "chartboost.com",
    "adsymptotic.com", "3lift.com", "triplelift.com", "gumgum.com", "undertone.com", "districtm.io",
    "onetag-sys.com", "rhythmone.com", "e-planning.net", "improvedigital.com", "seedtag.com",
    # data brokers / cookie syncing
    "demdex.net", "krxd.net", "bluekai.com", "exelator.com", "agkn.com", "rlcdn.com", "tapad.com",
    "crwdcntrl.net", "adsymptotic.net", "mathtag.com", "eyeota.net", "liadm.com", "id5-sync.com",
    "quantserve.com", "quantcount.com", "scorecardresearch.com", "comscore.com", "2o7.net",
    # analytics / session recording beacons
    "hotjar.com", "hotjar.io", "mouseflow.com", "crazyegg.com", "fullstory.com", "luckyorange.com",
    "inspectlet.com", "clarity.ms", "mc.yandex.ru", "chartbeat.com", "chartbeat.net", "heapanalytics.com",
    "mixpanel.com", "api.amplitude.com", "api2.amplitude.com", "cdn.amplitude.com", "nr-data.net",
    "hs-analytics.net", "track.hubspot.com", "cdn.segment.com", "api.segment.io", "kissmetrics.com",
    "parsely.com", "cdn.parsely.com", "statcounter.com", "histats.com", "clicky.com", "getclicky.com",
    # social trackers / pixels (not the social sites themselves)
    "connect.facebook.net", "pixel.facebook.com", "analytics.twitter.com", "ads-twitter.com",
    "static.ads-twitter.com", "ads.linkedin.com", "px.ads.linkedin.com", "analytics.tiktok.com",
    "ads.tiktok.com", "ct.pinterest.com", "analytics.pinterest.com", "sc-static.net", "tr.snapchat.com",
    "bat.bing.com", "ads.reddit.com", "events.redditmedia.com",
    # share widgets / attribution SDKs
    "addthis.com", "sharethis.com", "appsflyer.com", "adjust.com", "kochava.com",
})


@lru_cache(maxsize=1)
def _all_hosts() -> frozenset[str]:
    extra = {h.strip().lower().lstrip(".") for h in env("BROWSER_EXTRA_BLOCK_HOSTS", [], list) if h.strip()}
    return AD_TRACKER_HOSTS | frozenset(extra)


def is_blocked_host(host: str | None) -> bool:
    """True when ``host`` (or one of its parent domains) is on the ad/tracker list."""
    if not host:
        return False
    host = host.strip().rstrip(".").lower()
    hosts = _all_hosts()
    if host in hosts:
        return True
    parts = host.split(".")
    return any(".".join(parts[i:]) in hosts for i in range(1, len(parts) - 1))

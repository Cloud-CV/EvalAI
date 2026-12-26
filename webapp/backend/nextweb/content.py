"""Normalize the limited rich text supported on both challenge pages."""

from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from rest_framework.exceptions import ValidationError

TAGS = frozenset(
    "p br hr ul ol li b strong a em i u s blockquote code pre h2 h3 h4 h5 h6 sub sup table tbody thead td tfoot th tr caption img span div figure figcaption".split()
)
HTML_FIELDS = {
    "description",
    "evaluation_details",
    "submission_guidelines",
    "terms_and_conditions",
    "leaderboard_description",
}


class RichText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out = []

    def handle_data(self, data):
        self.out.append(escape(data, quote=False))

    def handle_starttag(self, tag, attrs):
        if tag not in TAGS:
            return
        result = ["<", tag]
        for name, value in attrs:
            if not value:
                continue
            if name in ("href", "src") and (tag, name) in (
                ("a", "href"),
                ("img", "src"),
            ):
                parsed = urlsplit(value)
                if parsed.scheme not in {
                    "http",
                    "https",
                    "mailto",
                } and not value.startswith("#"):
                    continue
                if tag == "img" and parsed.scheme != "https":
                    continue
            elif name not in {"title", "alt", "rowspan", "colspan"}:
                continue
            result.append(f' {name}="{escape(value, quote=True)}"')
        self.out.extend(result + [">"])

    def handle_endtag(self, tag):
        if tag in TAGS and tag not in {"br", "hr", "img"}:
            self.out.append(f"</{tag}>")


def normalize(data):
    for key in HTML_FIELDS.intersection(data):
        if not isinstance(data[key], str) or len(data[key]) > 500000:
            raise ValidationError({key: "Use up to 500,000 characters."})
        parser = RichText()
        try:
            parser.feed(data[key])
            parser.close()
        except (ValueError, AssertionError) as exc:
            raise ValidationError(
                {key: "Check the formatting and links."}
            ) from exc
        data[key] = "".join(parser.out)

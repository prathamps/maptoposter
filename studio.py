"""A small local page for composing posters by eye.  Run: python studio.py"""
import argparse
import io
import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import create_map_poster as poster

DRAWING = threading.Lock()      # matplotlib isn't thread-safe
latest = 0                      # number of the newest preview; older ones give up
stage = ""                      # what the newest preview is doing
TYPES = {"png": "image/png", "svg": "image/svg+xml", "pdf": "application/pdf"}


class Studio(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                self.reply((poster.ROOT / "studio.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/font":
                self.reply((poster.FONTS_DIR / "Roboto-Regular.ttf").read_bytes(), "font/ttf")
            elif url.path == "/themes":
                themes = {name: poster.load_theme(name) for name in poster.get_available_themes()}
                self.reply(json.dumps(themes).encode(), "application/json")
            elif url.path == "/examples/venice.png":
                self.reply((poster.ROOT / "examples" / "venice.png").read_bytes(), "image/png")
            elif url.path == "/search":
                places = poster.suggest_places(" ".join(params.get("q", "").split()))
                self.reply(json.dumps(places).encode(), "application/json")
            elif url.path == "/progress":
                self.reply(stage.encode(), "text/plain; charset=utf-8")
            elif url.path == "/cancel":
                self.start_turn(0)
                self.reply(b"", "text/plain")
            elif url.path == "/poster":
                self.send_poster(params)
            else:
                self.send_error(404)
        except poster.PosterError as error:
            self.reply(str(error).encode(), "text/plain; charset=utf-8", 422)
        except Exception as error:
            self.log_error("%r", error)
            self.reply("Something went wrong drawing this one.".encode(), "text/plain; charset=utf-8", 500)

    def start_turn(self, turn):
        global latest, stage
        latest, stage = turn, ""

    def send_poster(self, params):
        turn = int(params["turn"]) if params.get("turn", "").isdigit() else None
        if turn:
            self.start_turn(turn)

        def report(text):
            global stage
            if turn:
                if turn != latest:
                    raise poster.Cancelled("Cancelled.")
                stage = text

        extension, size = params.get("format", "png"), params.get("size", "12x16")
        if extension not in TYPES:
            raise poster.PosterError("Unknown format.")
        colors = poster.load_theme(params.get("theme", poster.DEFAULT_THEME))
        lat, lon = poster.parse_center(params.get("center", ""))
        title = params.get("title", "").strip() or "Untitled"
        try:
            distance = int(params.get("distance", poster.DEFAULT_DISTANCE))
        except ValueError:
            raise poster.PosterError("Distance must be a number of metres.") from None
        city = poster.load_area(lat, lon, distance, size, report)       # the slow part, outside the lock
        with DRAWING:
            fig = poster.draw_poster(city, colors, title, params.get("subtitle", ""), lat, lon, poster.SIZES[size])
            image = io.BytesIO()
            fig.savefig(image, format=extension, dpi=1300 / poster.SIZES[size][0] if turn else 300)
        headers = {"X-Half-Width": str(city.half_width)}
        if not turn:
            name = poster.output_path(title, params.get("theme", poster.DEFAULT_THEME), extension).name
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
        self.reply(image.getvalue(), TYPES[extension], headers=headers)

    def reply(self, body, content_type, status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            self.close_connection = True        # the page moved on to a newer preview

    def log_request(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Studio)
    address = f"http://127.0.0.1:{args.port}"
    print(f"Studio running at {address} (Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

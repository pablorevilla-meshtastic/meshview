"""Main web server routes and page rendering for Meshview."""

import asyncio
import datetime
import logging
import os
import pathlib
import re
import ssl
from dataclasses import dataclass

import pydot
from aiohttp import web
from google.protobuf import text_format
from google.protobuf.message import Message
from jinja2 import (
    ChoiceLoader,
    Environment,
    FileSystemLoader,
    PackageLoader,
    Undefined,
    select_autoescape,
)
from markupsafe import Markup

from meshtastic.protobuf.mesh_pb2 import Routing
from meshtastic.protobuf.portnums_pb2 import PortNum
from meshview import (
    config,
    database,
    decode_payload,
    migrations,
    models,
    store,
    theme,
    traceroute,
)
from meshview.__version__ import (
    __version_string__,
)
from meshview.deps import check_optional_deps
from meshview.i18n import load_catalogs
from meshview.web_api import api

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(filename)s:%(lineno)d [pid:%(process)d] %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

logger = logging.getLogger(__name__)
SEQ_REGEX = re.compile(r"seq \d+")
SOFTWARE_RELEASE = __version_string__  # Keep for backward compatibility
CONFIG = config.CONFIG


def frontend_environments(base: Environment, templates: pathlib.Path) -> dict[str, Environment]:
    """Discover frontend folders with HTML templates and give them the modern fallback."""
    frontends = {"modern": base}
    for folder in templates.iterdir():
        if (
            folder.name != "modern"
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", folder.name)
            and folder.is_dir()
            and any(template.is_file() for template in folder.glob("*.html"))
        ):
            frontends[folder.name] = base.overlay(
                loader=ChoiceLoader([FileSystemLoader(folder), base.loader])
            )
    return frontends


env = Environment(
    loader=ChoiceLoader([PackageLoader("meshview", "templates/modern"), PackageLoader("meshview")]),
    autoescape=select_autoescape(),
)
FRONTENDS = frontend_environments(env, pathlib.Path(__file__).resolve().parent / "templates")
SITE_FRONTEND = config.site_frontend(CONFIG.get("site", {}), FRONTENDS)

# Start Database
database.init_database(CONFIG["database"]["connection_string"])
check_optional_deps()

BASE_DIR = os.path.dirname(__file__)
LANG_DIR = os.path.join(BASE_DIR, "lang")
env.globals.update(
    ui_translations={},
    ui_language="en",
    tr=lambda source: source,
    map_tiles=config.map_tiles({}),
    theme_css="",
)

with open(os.path.join(os.path.dirname(__file__), '1x1.png'), 'rb') as png:
    empty_png = png.read()


@dataclass
class Packet:
    """UI-friendly packet wrapper for templates and API payloads."""

    id: int
    packet_id: int | None
    from_node_id: int
    from_node: models.Node
    to_node_id: int
    to_node: models.Node
    channel: str
    portnum: int
    data: str
    raw_mesh_packet: object
    raw_payload: object
    payload: str
    pretty_payload: Markup
    import_time_us: int

    @classmethod
    def from_model(cls, packet):
        """Convert a Packet ORM model into a presentation-friendly Packet."""
        mesh_packet, payload = decode_payload.decode(packet)
        pretty_payload = None

        if mesh_packet:
            mesh_packet.decoded.payload = b""
            text_mesh_packet = text_format.MessageToString(mesh_packet)
        else:
            text_mesh_packet = "Did node decode"

        if payload is None:
            text_payload = "Did not decode"
        elif (
            packet.portnum == PortNum.ROUTING_APP
            and isinstance(payload, Routing)
            and payload.WhichOneof("variant") == "error_reason"
        ):
            # error_reason NONE is the implicit ACK, not a failure.
            text_payload = (
                "ACK"
                if payload.error_reason == Routing.Error.NONE
                else f"NAK: {decode_payload.enum_name(Routing.Error, payload.error_reason)}"
            )
        elif isinstance(payload, Message):
            text_payload = text_format.MessageToString(payload)
        elif packet.portnum == PortNum.TEXT_MESSAGE_APP and packet.to_node_id != 0xFFFFFFFF:
            text_payload = "<redacted>"
        elif isinstance(payload, bytes):
            text_payload = payload.decode("utf-8", errors="replace")  # decode bytes safely
        else:
            text_payload = str(payload)

        if payload:
            if (
                packet.portnum == PortNum.POSITION_APP
                and getattr(payload, "latitude_i", None)
                and getattr(payload, "longitude_i", None)
            ):
                pretty_payload = Markup(
                    f'<a href="https://www.google.com/maps/search/?api=1&query={payload.latitude_i * 1e-7},{payload.longitude_i * 1e-7}" target="_blank">map</a>'
                )

        packet_id = None
        if mesh_packet and mesh_packet.id:
            packet_id = mesh_packet.id

        return cls(
            id=packet.id,
            packet_id=packet_id,
            from_node=packet.from_node,
            from_node_id=packet.from_node_id,
            to_node=packet.to_node,
            to_node_id=packet.to_node_id,
            channel=packet.channel,
            portnum=packet.portnum,
            data=text_mesh_packet,
            payload=text_payload,  # now always a string
            pretty_payload=pretty_payload,
            import_time_us=packet.import_time_us,  # <-- include microseconds
            raw_mesh_packet=mesh_packet,
            raw_payload=payload,
        )


async def build_trace(node_id):
    """Build a recent GPS trace list for a node using position packets."""
    trace = []
    for raw_p in await store.get_packets_from(
        node_id, PortNum.POSITION_APP, since=datetime.timedelta(hours=24)
    ):
        p = Packet.from_model(raw_p)
        if not p.raw_payload or not p.raw_payload.latitude_i or not p.raw_payload.longitude_i:
            continue
        trace.append((p.raw_payload.latitude_i * 1e-7, p.raw_payload.longitude_i * 1e-7))

    if not trace:
        for raw_p in await store.get_packets_from(node_id, PortNum.POSITION_APP):
            p = Packet.from_model(raw_p)
            if not p.raw_payload or not p.raw_payload.latitude_i or not p.raw_payload.longitude_i:
                continue
            trace.append((p.raw_payload.latitude_i * 1e-7, p.raw_payload.longitude_i * 1e-7))
            break

    return trace


async def build_neighbors(node_id):
    """Return neighbor node metadata for the given node ID."""
    packets = await store.get_packets_from(node_id, PortNum.NEIGHBORINFO_APP, limit=1)
    packet = packets.first()

    if not packet:
        return []

    _, payload = decode_payload.decode(packet)
    neighbors = {}

    # Gather node information asynchronously
    tasks = {n.node_id: store.get_node(n.node_id) for n in payload.neighbors}
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    for neighbor, node in zip(payload.neighbors, results, strict=False):
        if isinstance(node, Exception):
            continue
        if node and node.last_lat and node.last_long:
            neighbors[neighbor.node_id] = {
                'node_id': neighbor.node_id,
                'snr': neighbor.snr,  # Fix dictionary keying issue
                'short_name': node.short_name,
                'long_name': node.long_name,
                'location': (node.last_lat * 1e-7, node.last_long * 1e-7),
            }

    return list(neighbors.values())  # Return a list of dictionaries


def node_id_to_hex(node_id):
    """Format a node_id in Meshtastic hex notation."""
    if node_id is None or isinstance(node_id, Undefined):
        return "Invalid node_id"  # i... have no clue
    if node_id == 4294967295:
        return "^all"
    else:
        return f"!{hex(node_id)[2:].zfill(8)}"


DOT_LABEL_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
DOT_LABEL_MAX_CHARS = 100


def dot_label_text(value):
    """Return a stored string so that a Graphviz label shows it as plain text.

    Names come from packets on the mesh. pydot quotes a label and escapes any `"` in it,
    but leaves backslashes alone, and Graphviz reads `\\` followed by `"` as a backslash and
    then the end of the string. Whatever follows in the name would be parsed as part of the
    graph. Doubling the backslashes keeps the whole name inside the label.

    Two more things in a name make Graphviz or the browser reject the graph: control
    characters (Graphviz stops at a NUL, and others are not allowed in the SVG it writes)
    and length (a quoted string may not exceed 16384 bytes). Control characters become
    spaces and the text is cut to 100 characters; the firmware allows 39 bytes for a long
    name.
    """
    text = DOT_LABEL_CONTROL_CHARS.sub(" ", str(value))[:DOT_LABEL_MAX_CHARS]
    return text.replace("\\", "\\\\")


def format_timestamp(timestamp):
    """Normalize timestamps to ISO 8601 strings."""
    if isinstance(timestamp, int):
        timestamp = datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
    return timestamp.isoformat(timespec="milliseconds")


env.filters["node_id_to_hex"] = node_id_to_hex
env.filters["format_timestamp"] = format_timestamp

# Initialize API module with dependencies
api.init_api_module(Packet, SEQ_REGEX, LANG_DIR)

# Create main routes table
routes = web.RouteTableDef()


def render_page(request: web.Request, template_name: str) -> web.Response:
    """Render the configured frontend for this installation."""
    kiosk = template_name == "map.html" and request.query.get("kiosk") == "1"
    frontend = "modern" if kiosk else SITE_FRONTEND
    template = FRONTENDS[frontend].get_template(template_name)
    return web.Response(
        text=template.render(
            site=CONFIG.get("site", {}), text_frontend=frontend == "text", page_path=request.path
        ),
        content_type="text/html",
    )


@routes.get("/")
@routes.get("/index")
@routes.get("/index.html")
async def index(request):
    """Render the home page for the selected frontend."""
    return render_page(request, "index.html")


# redirect for backwards compatibility
@routes.get("/packet_list/{packet_id}")
async def redirect_packet_list(request):
    packet_id = request.match_info["packet_id"]
    raise web.HTTPFound(location=f"/node/{packet_id}")


# Generic static HTML route
async def serve_page(request):
    """Serve static HTML pages from meshview/static."""
    page = request.match_info["page"]

    # default to index.html if no extension
    if not page.endswith(".html"):
        page = f"{page}.html"

    # aiohttp lets an encoded slash (%2F) through a single path segment, so resolve the
    # final path and make sure it is still inside the static directory.
    static_root = (pathlib.Path(__file__).parent / "static").resolve()
    html_file = (static_root / page).resolve()
    if static_root not in html_file.parents or not html_file.is_file():
        raise web.HTTPNotFound(text=f"Page '{page}' not found")

    content = html_file.read_text(encoding="utf-8")
    # The standalone pages carry the stock palette; give them the site's colours too.
    theme_css = env.globals.get("theme_css")
    if theme_css and "</head>" in content:
        content = content.replace(
            "</head>", f'<style id="site-theme">\n{theme_css}\n</style>\n</head>', 1
        )
    return web.Response(text=content, content_type="text/html")


@routes.get("/docs/{doc}")
async def serve_doc(request):
    """Serve documentation files from docs/ (markdown)."""
    doc = request.match_info["doc"]
    docs_root = pathlib.Path(__file__).parent.parent / "docs"
    doc_path = (docs_root / doc).resolve()

    if not doc_path.is_file() or docs_root not in doc_path.parents:
        raise web.HTTPNotFound(text="Document not found")

    content = doc_path.read_text(encoding="utf-8")
    return web.Response(text=content, content_type="text/markdown")


@routes.get("/net")
async def net(request):
    return render_page(request, "net.html")


@routes.get("/map")
@routes.get("/map.html")
async def map(request):
    return render_page(request, "map.html")


@routes.get("/reliability")
async def reliability(request):
    return render_page(request, "reliability.html")


@routes.get("/nodelist")
async def nodelist(request):
    return render_page(request, "nodelist.html")


@routes.get("/firehose")
async def firehose(request):
    return render_page(request, "firehose.html")


@routes.get("/chat")
async def chat(request):
    return render_page(request, "chat.html")


@routes.get("/packet/{packet_id}")
async def new_packet(request):
    return render_page(request, "packet.html")


@routes.get("/node/{from_node_id}")
async def firehose_node(request):
    return render_page(request, "node.html")


@routes.get("/nodegraph")
async def nodegraph(request):
    return render_page(request, "nodegraph.html")


@routes.get("/top")
async def top(request):
    return render_page(request, "top.html")


@routes.get("/stats")
async def stats(request):
    return render_page(request, "stats.html")


@routes.get("/traceroute/{packet_id}")
async def traceroute_page(request):
    return render_page(request, "traceroute.html")


# Keep !!
@routes.get("/graph/traceroute/{packet_id}")
async def graph_traceroute(request):
    try:
        packet_id = api.parse_db_int(request.match_info['packet_id'])
    except ValueError:
        raise web.HTTPBadRequest(text="packet_id must be an integer") from None
    traceroutes = list(await store.get_traceroute(packet_id))

    packet = await store.get_packet(packet_id)
    if not packet:
        return web.Response(
            status=404,
        )

    node_ids = set()
    for tr in traceroutes:
        route = decode_payload.decode_payload(PortNum.TRACEROUTE_APP, tr.route)
        if route is None:
            continue
        node_ids.add(tr.gateway_node_id)
        for node_id in route.route:
            node_ids.add(node_id)
    node_ids.add(packet.from_node_id)
    node_ids.add(packet.to_node_id)

    nodes = {}
    async with asyncio.TaskGroup() as tg:
        for node_id in node_ids:
            nodes[node_id] = tg.create_task(store.get_node(node_id))

    graph = pydot.Dot('traceroute', graph_type="digraph")

    paths = set()
    node_color = {}
    mqtt_nodes = set()
    saw_reply = set()
    dest = None
    node_seen_time = {}
    for tr in traceroutes:
        if tr.done:
            saw_reply.add(tr.gateway_node_id)
        if tr.done and dest:
            continue
        route = decode_payload.decode_payload(PortNum.TRACEROUTE_APP, tr.route)
        if route is None:
            continue
        path = traceroute.forward_path(
            packet.from_node_id,
            packet.to_node_id,
            route.route,
            tr.done,
            tr.gateway_node_id,
        )
        if not path:
            continue
        if tr.done:
            dest = path[-1]

        if not tr.done and tr.gateway_node_id not in node_seen_time and tr.import_time_us:
            node_seen_time[path[-1]] = tr.import_time_us

        mqtt_nodes.add(tr.gateway_node_id)
        node_color[path[-1]] = '#' + hex(hash(tuple(path)))[3:9]
        paths.add(tuple(path))

    used_nodes = set()
    for path in paths:
        used_nodes.update(path)

    import_times = [tr.import_time_us for tr in traceroutes if tr.import_time_us]
    if import_times:
        first_time = min(import_times)
    else:
        first_time = 0

    for node_id in used_nodes:
        node = await nodes[node_id]
        if not node:
            node_name = node_id_to_hex(node_id)
        else:
            node_name = (
                f'[{dot_label_text(node.short_name)}] {dot_label_text(node.long_name)}\n'
                f'{node_id_to_hex(node_id)}\n{dot_label_text(node.role)}'
            )
        if node_id in node_seen_time:
            ms = (node_seen_time[node_id] - first_time) / 1000
            node_name += f'\n {ms:.2f}ms'
        style = 'dashed'
        if node_id == dest:
            style = 'filled'
        elif node_id in mqtt_nodes:
            style = 'solid'

        if node_id in saw_reply:
            style += ', diagonals'

        graph.add_node(
            pydot.Node(
                str(node_id),
                label=node_name,
                shape='box',
                color=node_color.get(node_id, 'black'),
                style=style,
                href=f"/node/{node_id}",
            )
        )

    for path in paths:
        color = '#' + hex(hash(tuple(path)))[3:9]
        for src, dest in zip(path, path[1:], strict=False):
            graph.add_edge(pydot.Edge(src, dest, color=color))

    return web.Response(
        body=graph.create_svg(),
        content_type="image/svg+xml",
    )


# Register the static-page fallback after named pages so it cannot shadow them.
routes.get("/{page}")(serve_page)


# Bundled libraries live in folders named after their version (leaflet-1.9.4/), so a
# path never changes content and browsers may keep it for good.
VERSIONED_VENDOR_PATH = re.compile(r"^/static/vendor/[^/]+-\d+(?:\.\d+)*/")


# Text responses worth compressing; images other than SVG are compressed already.
COMPRESSIBLE_TYPES = {
    "application/json",
    "image/svg+xml",
    "text/html",
    "text/markdown",
    "text/plain",
}
# Below this size gzip saves too little to pay for itself.
COMPRESS_MIN_BYTES = 1024


@web.middleware
async def compress_responses(request, handler):
    """Gzip API and page responses for browsers that accept it.

    The node list alone is about 200 KB of JSON for a few hundred nodes and shrinks to
    about a sixth. Files under /static/ are served by aiohttp's file sender instead and
    are not touched here.
    """
    response = await handler(request)
    if (
        type(response) is web.Response
        and not response.prepared
        and isinstance(response.body, bytes)
        and len(response.body) >= COMPRESS_MIN_BYTES
        and response.content_type in COMPRESSIBLE_TYPES
        and "Content-Encoding" not in response.headers
    ):
        # Caches in between must keep the gzipped and plain copies apart.
        response.headers.add("Vary", "Accept-Encoding")
        if "gzip" in request.headers.get("Accept-Encoding", "").lower():
            response.enable_compression(web.ContentCoding.gzip)
    return response


async def set_static_cache_headers(request, response):
    """Tell browsers how long they may reuse /static/ files.

    Without Cache-Control, browsers guess from Last-Modified and kept serving the
    previous release's JavaScript after an upgrade. Our own files must be revalidated
    on every use (aiohttp answers 304 Not Modified while they are unchanged); versioned
    vendor files are cached for a year.
    """
    path = request.path
    if not path.startswith("/static/") or "Cache-Control" in response.headers:
        return
    if VERSIONED_VENDOR_PATH.match(path):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = "no-cache"


async def run_server():
    """Start the aiohttp web server after migrations are complete."""
    # Wait for database migrations to complete before starting web server
    logger.info("Checking database schema status...")
    database_url = CONFIG["database"]["connection_string"]

    # Wait for migrations to complete (writer app responsibility)
    migration_ready = await migrations.wait_for_migrations(
        database.engine, database_url, max_retries=30, retry_delay=2
    )

    if not migration_ready:
        logger.error("Database schema is not up to date. Cannot start web server.")
        raise RuntimeError("Database schema version mismatch - migrations not complete")

    logger.info("Database schema verified - starting web server")

    language = CONFIG.get("site", {}).get("language", "en")
    catalog = await load_catalogs(LANG_DIR, language)
    ui_translations = catalog.get("ui", {})
    env.globals.update(
        ui_translations=ui_translations,
        ui_language=language,
        tr=lambda source: ui_translations.get(source, source),
        # The site message is the installation's tagline: page description and footer.
        site_description=CONFIG.get("site", {}).get("message", "").strip(),
        map_tiles=config.map_tiles(CONFIG.get("site", {})),
        theme_css=theme.theme_css(CONFIG.get("theme", {}), CONFIG.get("theme_dark", {})),
    )

    app = web.Application(middlewares=[compress_responses])
    app.on_response_prepare.append(set_static_cache_headers)
    app.router.add_static("/static/", pathlib.Path(__file__).parent / "static")
    app.add_routes(api.routes)  # Add API routes
    app.add_routes(routes)  # Add main web routes

    # Check if access logging should be disabled
    enable_access_log = CONFIG.get("logging", {}).get("access_log", "False").lower() == "true"
    access_log_handler = None if not enable_access_log else logging.getLogger("aiohttp.access")

    runner = web.AppRunner(app, access_log=access_log_handler)
    await runner.setup()
    if CONFIG["server"]["tls_cert"]:
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(CONFIG["server"]["tls_cert"])
        logger.info(f"TLS enabled with certificate: {CONFIG['server']['tls_cert']}")
    else:
        ssl_context = None
        logger.info("TLS disabled")
    if host := CONFIG["server"]["bind"]:
        port = CONFIG["server"]["port"]
        protocol = "https" if ssl_context else "http"
        site = web.TCPSite(runner, host, port, ssl_context=ssl_context)
        await site.start()
        api.STATS_TOTALS.start_refresh()
        # Display localhost instead of wildcard addresses for usability
        display_host = "localhost" if host in ("0.0.0.0", "*", "::") else host
        logger.info(f"Web server started at {protocol}://{display_host}:{port}")
    while True:
        await asyncio.sleep(3600)  # sleep forever

import zmq
import numpy as np
import time
import uuid
import warnings
import json
from .ui_state import META_KEY, declarations, merge_state, presentation_requested, grid_cell
from .xy import SENDING_XY, xy_declarations, normalize_xy
from collections import OrderedDict, namedtuple
from copy import deepcopy
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union

###################
# ZMQ Networking #
##################

#Get the context for networking setup
context = zmq.Context()

#Socket to talk to server
#Using the pub - sub paradigm to communicate
socket = context.socket(zmq.PUB)

#Return channel socket: the server PUSHes control events (button clicks and
# slider values) to us over a second ZMQ socket whose endpoint tracks the
# main data socket (default port = data port + 1).
control_socket = context.socket(zmq.PULL)
control_socket.setsockopt(zmq.RCVHWM, 1000)
#Non-blocking local state for controls, drained on each poll_controls() call
_control_values = {}
_control_button_events = []
_grid_requests = []
_last_control_poll = time.monotonic()

# Cached payload of the most recent initialize_plots() call. The server
# uses this to recover from its own crashes: when its tab loses the
# config, it pushes a "resend_config" control event over the return
# channel, and poll_controls() re-PUBs this dict so the plot reattaches
# without the user restarting their script. None until first call.
plot_desc_dict = None

#Global variable to keep track of last connected address
# default is fixed publisher mode, therefore you don't connect
# to an address
prev_address = None

#This address will be used to bind any incoming subscriber on port 5555
# to the publisher
bind_address = "tcp://*:5555"
#Matching bind address for the return (control) channel, default port+1.
control_bind_address = "tcp://*:5556"
#Current data port, so configure_port / configure_ip can derive the control port.
current_data_port = 5555

# The subscriber or the publisher must be fixed
# set which is which here
known_pi_address_prev = True
# Add flag to indicate if we ever failed to bind
failed_bind = False

## Define the default behaviour of the pi

# Assume that you know the ip address of the pi
if known_pi_address_prev:

    try:
        #Attempt to bind to incoming addresses on the port
        socket.bind(bind_address)
        control_socket.bind(control_bind_address)

        #Sleep so that the subscriber can join
        time.sleep(0.2)

    #If you cannot connect to the socket, alert user and continue
    except zmq.error.ZMQError as e:
        failed_bind = True

        print("rtplot.client: Could not connect to default address '{}'".format(e))
        print("               There might be another client running")
        print("               This is fine if doing local plots")

# Secondary default behavior is that you know the ip address
# of the computer that will plot
else:
    #Connect to the computer that will plot information
    socket.connect(prev_address)


############################
# PyQTgraph Configuration #
###########################

#Create definitions for categories. "3" used to be SAVE_PLOT (parquet
#output); that feature has been removed. The numeric value is reserved
#so the server still recognizes it and quietly ignores messages sent
#by any pre-0.3 client still in the wild.
SENDING_PLOT_UPDATE = "0"
SENDING_DATA = "1"
SENDING_DISPLAY = "4"
SENDING_TEXT_INPUT = "5"
SENDING_UI_STATE = "6"
_session = uuid.uuid4().hex
_generation = 0
_ui_revision = 0
_ui_state = {"controls": {}, "sections": {}}
_view = {}
_control_registry = {}
_server_capabilities = set()
_source_epoch = None
_last_ui_publish = 0.0
_xy_plots = {}
# Values the application confirmed together with a grid selection, keyed by
# control ID as {"value": ..., "revision": UI revision that set it}. Resent with
# UI state so a restarted server restores them; applied once per revision.
_ui_values = {}

#One discrete grid selection request; request_id is unique per browser action.
GridRequest = namedtuple("GridRequest", ["id", "x", "y", "request_id"])


class ControlState(namedtuple("ControlState", ["values", "buttons"])):
    """Result of poll_controls(): ``values``, ``buttons`` and ``grid_requests``.

    ``grid_requests`` (a list of GridRequest) is an attribute rather than a
    tuple item, so existing ``values, buttons = poll_controls()`` code works.
    """
    grid_requests = ()

    def __new__(cls, values, buttons, grid_requests=()):
        self = super().__new__(cls, values, buttons)
        self.grid_requests = list(grid_requests)
        return self


##########################################
# Typed plot / controls configuration API #
##########################################
#
# These dataclasses are an alternative to the dict-based configuration
# accepted by initialize_plots(). Both APIs coexist — the typed form
# serializes to the exact same on-the-wire dict, so the server is
# unaware of which one the caller used.
#
#   client.initialize_plots([
#       client.Plot(names=["signal"], yrange=(-6, 6), title="demo"),
#       client.ControlsRow([client.Button("reset", "Reset")]),
#   ])
#
# is equivalent to the classic:
#
#   client.initialize_plots([
#       {"names": ["signal"], "yrange": [-6, 6], "title": "demo"},
#       {"controls": [{"type": "button", "id": "reset", "label": "Reset"}]},
#   ])


def _drop_none(d):
    # Wire format treats missing keys as "use default"; None would
    # JSON-serialize to null which the server wouldn't handle.
    return {k: v for k, v in d.items() if v is not None}


def _range_to_list(r):
    # yrange/xrange go over the wire as JSON lists.
    return list(r) if r is not None else None


@dataclass
class Plot:
    """A single plot with optional styling.

    All fields beyond ``names`` are optional and mirror the styled-plot
    dict keys documented in ``docs/api.md``.
    """
    names: List[str]
    colors: Optional[List[str]] = None
    line_style: Optional[List[str]] = None
    show: Optional[List[bool]] = None
    line_width: Optional[float] = None
    title: Optional[str] = None
    xlabel: Optional[str] = None
    ylabel: Optional[str] = None
    yrange: Optional[Tuple[float, float]] = None
    xrange: Optional[int] = None
    height: Optional[float] = None
    section: Optional[str] = None
    min_height: Optional[int] = None
    id: Optional[str] = None
    mode: Optional[str] = None
    xscale: Optional[str] = None

    def to_dict(self):
        return _drop_none({
            "names": list(self.names),
            "colors": list(self.colors) if self.colors is not None else None,
            "line_style": list(self.line_style) if self.line_style is not None else None,
            "show": list(self.show) if self.show is not None else None,
            "line_width": self.line_width,
            "title": self.title,
            "xlabel": self.xlabel,
            "ylabel": self.ylabel,
            "yrange": _range_to_list(self.yrange),
            "xrange": self.xrange,
            "height": self.height,
            "section": self.section, "min_height": self.min_height,
            "id": self.id, "mode": self.mode, "xscale": self.xscale,
        })


@dataclass
class PlotRow:
    """A group of plots with its own column count in the browser."""
    plots: List[Union[Plot, dict]]
    columns: int
    section: Optional[str] = None

    def to_dict(self):
        if isinstance(self.columns, bool) or not isinstance(self.columns, int) or self.columns < 1:
            raise ValueError("PlotRow.columns must be a positive integer")
        if not self.plots:
            raise ValueError("PlotRow.plots must contain at least one plot")
        plots = [
            p.to_dict() if hasattr(p, "to_dict") else p
            for p in self.plots
        ]
        if any(not isinstance(p, dict) or "names" not in p
               or any(k in p for k in ("plots", "controls", "non_plot_labels"))
               for p in plots):
            raise ValueError("PlotRow can contain only plot descriptions")
        return _drop_none({"columns": self.columns, "plots": plots, "section": self.section})


@dataclass
class Checkbox:
    """A change request; checked state is set with UI state ``selected``."""
    id: str
    label: str

    def to_dict(self):
        return {"type": "checkbox", "id": self.id, "label": self.label}


@dataclass
class Button:
    id: str
    label: str
    color: Optional[str] = None
    height: Optional[float] = None
    appearance: Optional[str] = None

    def to_dict(self):
        return _drop_none({
            "type": "button", "id": self.id, "label": self.label,
            "color": self.color, "height": self.height, "appearance": self.appearance,
        })


@dataclass
class Slider:
    id: str
    label: str
    min: float
    max: float
    value: float = 0.0
    step: Optional[float] = None
    format: Optional[str] = None
    color: Optional[str] = None
    height: Optional[float] = None

    def to_dict(self):
        return _drop_none({
            "type": "slider", "id": self.id, "label": self.label,
            "min": self.min, "max": self.max, "value": self.value,
            "step": self.step, "format": self.format,
            "color": self.color, "height": self.height,
        })


@dataclass
class Dial:
    id: str
    label: str
    min: float
    max: float
    value: float = 0.0
    step: Optional[float] = None
    sensitivity: Optional[float] = None
    format: Optional[str] = None
    color: Optional[str] = None
    height: Optional[float] = None

    def to_dict(self):
        return _drop_none({
            "type": "dial", "id": self.id, "label": self.label,
            "min": self.min, "max": self.max, "value": self.value,
            "step": self.step, "sensitivity": self.sensitivity,
            "format": self.format, "color": self.color,
            "height": self.height,
        })


@dataclass
class Display:
    id: str
    label: str
    format: Optional[str] = None
    height: Optional[float] = None
    appearance: Optional[str] = None

    def to_dict(self):
        return _drop_none({
            "type": "display", "id": self.id, "label": self.label,
            "format": self.format, "height": self.height, "appearance": self.appearance,
        })


@dataclass
class Text:
    id: str
    label: str
    value: str = ""
    height: Optional[float] = None
    appearance: Optional[str] = None

    def to_dict(self):
        return _drop_none({
            "type": "text", "id": self.id, "label": self.label,
            "value": self.value, "height": self.height, "appearance": self.appearance,
        })


@dataclass
class TextInput:
    id: str
    label: str
    value: str = ""
    placeholder: Optional[str] = None
    max_length: Optional[int] = None
    height: Optional[float] = None

    def to_dict(self):
        return _drop_none({
            "type": "text_input", "id": self.id, "label": self.label,
            "value": self.value, "placeholder": self.placeholder,
            "max_length": self.max_length, "height": self.height,
        })


@dataclass
class Dropdown:
    """Single choice control. Omitted value selects the first option."""
    id: str
    label: str
    options: List[Union[str, dict]]
    value: Optional[str] = None
    height: Optional[float] = None

    def to_dict(self):
        return _drop_none({"type": "dropdown", "id": self.id, "label": self.label,
                           "options": self.options, "value": self.value, "height": self.height})


@dataclass
class GridPicker:
    """Discrete X/Y coordinate picker (browser server >= 0.8.0).

    Options are strings or {"value", "label"} dictionaries with IDs unique per
    axis. X increases left to right; y_options[0] is the bottom row. ``value``
    is the confirmed (x, y) pair and defaults to the first X and Y options.
    ``active=False`` shows the pair as remembered rather than active.
    """
    id: str
    label: str
    x_options: List[Union[str, dict]]
    y_options: List[Union[str, dict]]
    x_label: str = ""
    y_label: str = ""
    value: Optional[Tuple[str, str]] = None
    active: Optional[bool] = None
    height: Optional[float] = None

    def to_dict(self):
        value = None if self.value is None else {"x": self.value[0], "y": self.value[1]}
        return _drop_none({"type": "grid_picker", "id": self.id, "label": self.label,
                           "x_label": self.x_label, "y_label": self.y_label,
                           "x_options": self.x_options, "y_options": self.y_options,
                           "value": value, "active": self.active, "height": self.height})


@dataclass
class ControlsRow:
    """A row of control widgets, rendered in place of a plot."""
    controls: List[Union[Button, Slider, Dial, Display, Text, TextInput, Dropdown, GridPicker, dict]] = field(default_factory=list)

    section: Optional[str] = None
    title: Optional[str] = None
    exclusive: Optional[bool] = None

    def to_dict(self):
        return _drop_none({"controls": [
            c.to_dict() if hasattr(c, "to_dict") else c
            for c in self.controls
        ], "section": self.section, "title": self.title, "exclusive": self.exclusive})


@dataclass
class Section:
    id: str
    title: str
    description: str = ""
    collapsible: bool = False
    collapsed: bool = False
    visible: bool = True
    navigation: str = "primary"
    density: str = "normal"
    show_heading: bool = True

    def to_dict(self):
        return dict(vars(self))


@dataclass
class View:
    sections: List[Union[Section, dict]]
    persistent_section: Optional[str] = None
    essential_controls: Optional[List[str]] = None

    def to_dict(self):
        return _drop_none({"sections": [s.to_dict() if hasattr(s, "to_dict") else s
                                        for s in self.sections],
                           "persistent_section": self.persistent_section, "essential_controls": self.essential_controls})


def local_plot():
    """Send data to a plot in the same computer"""

    local_address = "tcp://127.0.0.1:5555"
    configure_ip(ip = local_address)

def configure_port(new_port:int):
    """Rebind the local publisher on ``new_port`` (bind mode only).

    This only affects the *bind* path — it re-opens the client's PUB
    socket on a new local port and expects the server to connect
    inbound. If you're in the usual "client connects to a remote
    server" mode, use ``configure_ip(host_or_ip, ...)`` with the
    ``host:port`` form instead; ``configure_port`` has no effect on
    the connect target.

    Keyword Arguments:
    new_port -- int, the local port to bind the data PUB socket on.
                The control return channel automatically uses the next
                port (``new_port + 1``).
    """
    #Create the new bind address
    new_bind_address = f"tcp://*:{new_port}"

    #Run the ip configuration
    configure_ip(known_pi_address=True, new_bind_address=new_bind_address)


def _parse_host_port(address, default_port=5555):
    """Split a 'tcp://host:port' or 'host[:port]' string into (host, port)."""
    s = address
    if s.startswith("tcp://"):
        s = s[len("tcp://"):]
    if s.startswith("*:"):
        host = "*"
        port_str = s[2:]
    elif ":" in s:
        host, port_str = s.rsplit(":", 1)
    else:
        host, port_str = s, str(default_port)
    try:
        port = int(port_str)
    except ValueError:
        port = default_port
    return host, port


def configure_ip(ip = None, known_pi_address = False, new_bind_address = None):
    """Connect to a subscriber at a specific IP address

    Inputs
    ------
    ip: Ip address or string formated to protocol:address:port
    known_pi_address: bool, if true, the plot server will connect to the client
    """

    ## Get the current address
    global prev_address
    global known_pi_address_prev
    global bind_address
    global control_bind_address
    global current_data_port

    ## Disconnect from the previous configuration
    # if known_pi_address_prev and not failed_bind:
    #     socket.unbind(bind_address)
    # elif prev_address is not None:
    #     socket.disconnect(prev_address)

    ## Format the incomming string
    #If you just get the ip address and no port, format correctly
    connect_address = None
    control_connect_address = None

    if ip is not None:
        num_colons = ip.count(':')

        #You only got the ip address
        if num_colons == 0:
            connect_address = "tcp://{}:5555".format(ip)
        #You got ip address and port
        elif num_colons == 1:
            connect_address = "tcp://{}".format(ip)
        #You got everything
        else:
            connect_address = ip

        host, data_port = _parse_host_port(connect_address)
        control_connect_address = f"tcp://{host}:{data_port + 1}"


    ## Connect to new configuration
    if(known_pi_address):

        if(new_bind_address is not None):
            print(f"rtplot.client: Connecting to address {new_bind_address}")
            socket.bind(new_bind_address)
            _, data_port = _parse_host_port(new_bind_address)
            new_control_bind = f"tcp://*:{data_port + 1}"
            control_socket.bind(new_control_bind)
            bind_address = new_bind_address
            control_bind_address = new_control_bind
            current_data_port = data_port
        else:
            #Bind incomming computers to the pi
            print(f"rtplot.client: Connecting to address {bind_address}")
            socket.bind(bind_address)
            control_socket.bind(control_bind_address)

        prev_address = None

    else:
        #Connect to the computer that will do the plotting
        print(f"rtplot.client: Connecting to address {connect_address}")
        socket.connect(connect_address)
        if control_connect_address is not None:
            control_socket.connect(control_connect_address)
        prev_address = connect_address

    #Remember the last configuration you had
    known_pi_address_prev = known_pi_address

    #Sleep so that the connection can be established
    time.sleep(1)

def send_array(A, flags=0, copy=True, track=False):
    """send a numpy array with metadata

    In mixed layouts, include only scrolling traces in declaration order.
    X/Y plots update separately through send_xy().
    Inputs
    ------
    A: (subplots,dim) np array to transmit
        subplots - the amount of subplots that are
                   defined in the current plot
        dim - the amount of data that you want to plot.
              This is not fixed
    """
    #If you get a float value, convert it to a numpy array
    if(isinstance(A,float) or isinstance(A,list)):
        A = np.array(A).reshape(-1,1)
    #If array is one dimensional, reshape to two dimensions
    if(len(A.shape) ==1):
        A = A.reshape(-1,1)
    #Create dict to reconstruct array
    md = dict(
        dtype = str(A.dtype),
        shape = A.shape,
    )

    _publish_ui_if_due()

    #Send category; one multipart message so PUB delivers or drops it whole
    socket.send_string(SENDING_DATA, flags | zmq.SNDMORE)
    #Send json description
    socket.send_json(md, flags | zmq.SNDMORE)
    #Send array
    socket.send(A, flags, copy=copy, track=track)


def send_xy(plot_id, x, y):
    """Replace an X/Y plot with shared increasing X and Y shaped (traces, N).

    A single trace also accepts one-dimensional Y. Matching empty arrays clear
    the plot. Logarithmic X requires positive coordinates. Values must be finite;
    compute FFT magnitudes, normalization and any dB conversion in the sender.
    Requires a browser server advertising ``xy_v1`` during initialize_plots().
    """
    if plot_id not in _xy_plots:
        raise ValueError(f"Unknown X/Y plot ID: {plot_id!r}")
    if "xy_v1" not in _server_capabilities:
        raise RuntimeError("X/Y plots require a browser server supporting xy_v1; update the server")
    x, y = normalize_xy(x, y, _xy_plots[plot_id])
    meta = {"id": plot_id, "session": _session, "generation": _generation,
            "num_samples": x.size, "num_traces": y.shape[0]}
    _publish_ui_if_due()
    socket.send_multipart([SENDING_XY.encode(), json.dumps(meta).encode(), x.tobytes(), y.tobytes()])


def initialize_plots(plot_descriptions=1, handshake_timeout=2.0, *, view=None, ui_state=None):
    """Send a json description of desired plot and block until the
    server acknowledges it.

    Without the handshake, a fast script that calls ``initialize_plots()``
    and immediately starts firing ``send_array()`` can lose the config
    frame to ZMQ's PUB/SUB slow-joiner window — the server then drops
    every subsequent data frame because no plot is declared yet and the
    browser just stays blank. We resend the config on a short schedule
    until the server PUSHes back a ``config_ack``, guaranteeing the
    plot is live by the time this call returns.

    Inputs
    ------
    plot_description:
        - int N: one plot with N anonymous traces
        - str: one plot with a single named trace
        - dict: one plot with full styling
        - list of str: one plot, one trace per name
        - list of list of str: one plot per sublist
        - list of dict: multiple plots, each with full styling
        - PlotRow or {"plots": [...], "columns": N}: a row with N columns
    handshake_timeout:
        Max seconds to wait for the config_ack. On timeout we print a
        warning and return (so an old server without the handshake
        feature, or a server on a flaky network, doesn't block the
        caller forever). Set to 0 to skip the handshake entirely.
        X/Y layouts require a confirmed xy_v1 capability and raise RuntimeError
        on timeout, an unsupported server, or a skipped handshake.
    view:
        Optional View or dictionary declaring sections and a persistent section.
        Requires a browser server >= 0.5.0; unconfirmed support emits a warning.
    ui_state:
        Optional initial controls/sections presentation overrides. Subsequent
        set_ui_state() patches preserve plots and values; None resets overrides.
    """
    global plot_desc_dict, _generation, _ui_revision, _ui_state, _view, _xy_plots
    global _control_registry, _server_capabilities, _source_epoch, _control_button_events, _last_control_poll
    global _grid_requests, _ui_values

    #Process int inputs
    if isinstance(plot_descriptions,int):
        plot_desc_dict = OrderedDict()
        plot_desc_dict["plot0"] = {"names":["Trace {}".format(i) for i in range (plot_descriptions)]}

    #Process string inputs
    elif isinstance(plot_descriptions, str):
        plot_desc_dict = OrderedDict()
        plot_desc_dict["plot0"] = {"names":[plot_descriptions]}

    #Process dictionary inputs
    elif isinstance(plot_descriptions, dict):
        plot_desc_dict = OrderedDict()
        plot_desc_dict["plot0"] = plot_descriptions

    #Process typed inputs (Plot / ControlsRow) passed alone
    elif hasattr(plot_descriptions, "to_dict"):
        plot_desc_dict = OrderedDict()
        plot_desc_dict["plot0"] = plot_descriptions.to_dict()

    #Process lists of things
    elif isinstance(plot_descriptions, list):

        #Process list of strings
        if isinstance(plot_descriptions[0],str):
            plot_desc_dict = OrderedDict()
            plot_desc_dict["plot0"] = {"names":plot_descriptions}

        # Prcoess list with lists
        if isinstance(plot_descriptions[0],list):
            plot_desc_dict = OrderedDict()
            for i,plot_desc in enumerate(plot_descriptions):
                plot_desc_dict["plot{}".format(i)] = {"names":plot_desc}

        #Process list of dicts or typed objects (Plot / ControlsRow),
        # including mixed lists — anything exposing .to_dict() is normalized
        # to the wire dict form.
        elif isinstance(plot_descriptions[0],dict) or hasattr(plot_descriptions[0], "to_dict"):
            plot_desc_dict = OrderedDict()
            for i,plot_desc in enumerate(plot_descriptions):
                if hasattr(plot_desc, "to_dict"):
                    plot_desc = plot_desc.to_dict()
                plot_desc_dict["plot{}".format(i)] = plot_desc

    #Throw error
    else:
        raise TypeError("Incorrect usage of initialize_plots, verify github for usage")

    _xy_plots = xy_declarations(plot_desc_dict)
    _view, _control_registry = declarations(plot_desc_dict, view)
    _ui_state = merge_state({"controls": {}, "sections": {}}, ui_state or {}, _control_registry, _view)
    _generation += 1
    _ui_revision = 0
    _source_epoch = None
    _server_capabilities = set()
    _control_button_events = []
    _grid_requests = []
    _ui_values = {}
    _last_control_poll = time.monotonic()
    _send_initialize_with_handshake(plot_desc_dict, handshake_timeout)
    if _xy_plots and "xy_v1" not in _server_capabilities:
        raise RuntimeError("X/Y plots require a browser server supporting xy_v1 and a successful "
                           "configuration handshake; update the server or check the connection")
    if any(c["type"] == "checkbox" for c in _control_registry.values()) and "checkbox_v1" not in _server_capabilities:
        raise RuntimeError("Checkbox controls require checkbox_v1; initialize a fallback layout instead")
    if any(c["type"] == "grid_picker" for c in _control_registry.values()) and "grid_picker_v1" not in _server_capabilities:
        # A grid on an older server would not enforce disabled cells or confirmed
        # selection. Callers fall back explicitly (for example, to a dropdown).
        raise RuntimeError("Grid pickers require an acknowledged rtplot browser server >= 0.8.0 "
                           "(grid_picker_v1); initialize a fallback layout instead")
    if (view is not None or ui_state is not None) and "ui_state_v1" not in _server_capabilities:
        warnings.warn("Sections/UI state require rtplot server >= 0.5.0. This server did not "
                      "confirm support: layout may be flat and disabled states are NOT enforced.",
                      RuntimeWarning, stacklevel=2)

    if any(c["type"] == "dropdown" for c in _control_registry.values()) and "dropdown_v1" not in _server_capabilities:
        warnings.warn("Dropdowns require rtplot browser server >= 0.6.1. This server did not "
                      "confirm support; dropdown controls may be missing or unenforced.",
                      RuntimeWarning, stacklevel=2)
    if presentation_requested(plot_desc_dict, _view) and "presentation_v1" not in _server_capabilities:
        warnings.warn("Presentation options require rtplot browser server >= 0.6.0. This server did not "
                      "confirm support; essential placement, groups, and styling may be ignored.",
                      RuntimeWarning, stacklevel=2)


def _send_initialize_with_handshake(cfg, timeout):
    """Publish ``cfg`` and block until the server acks it.

    Any control events (button presses, slider updates) that happen to
    arrive during the handshake are stashed in the module-level caches
    so the next ``poll_controls()`` call still sees them — we don't
    want the handshake to swallow real user interaction.
    """
    global _control_button_events

    def _send_once():
        socket.send_string(SENDING_PLOT_UPDATE, zmq.SNDMORE)
        socket.send_json(_wire_config(cfg))

    _send_once()

    if timeout is None or timeout <= 0:
        return  # opt-out: fire-and-forget like the pre-handshake behavior

    deadline = time.time() + timeout
    resend_interval = 0.2
    last_send = time.time()

    poller = zmq.Poller()
    poller.register(control_socket, zmq.POLLIN)

    while time.time() < deadline:
        remaining_ms = max(10, int((deadline - time.time()) * 1000))
        next_resend_ms = max(1, int((last_send + resend_interval - time.time()) * 1000))
        wait_ms = min(remaining_ms, next_resend_ms)
        events = dict(poller.poll(wait_ms))
        if control_socket in events:
            try:
                event = control_socket.recv_json(flags=zmq.NOBLOCK)
            except (zmq.Again, zmq.ZMQError):
                continue
            evtype = event.get("type")
            if evtype == "config_ack":
                if _accept_ack(event):
                    return
            elif evtype == "button" and _current_event(event):
                _control_button_events.append(event.get("id"))
            elif evtype == "grid" and _current_event(event):
                _grid_requests.append(_grid_request(event))
            elif evtype == "slider":
                _control_values[event.get("id")] = float(event.get("value", 0.0))
            elif evtype == "text":
                _control_values[event.get("id")] = str(event.get("value", ""))
            # Unknown / resend_config: ignore during handshake.
        # Resend if the window elapsed without an ack; PUB/SUB will
        # drop the first send during slow-join but retries land.
        if time.time() - last_send >= resend_interval:
            _send_once()
            last_send = time.time()

    print(
        "rtplot.client: initialize_plots() timed out waiting for server ack"
        f" after {timeout:.1f}s — the plot config may have been dropped."
        " If you're on an older server (rtplot < 0.4.9) this warning is"
        " expected and harmless."
    )


def _wire_config(cfg):
    # Old servers already skip non_plot_labels entries. Metadata adds no traces.
    return {**cfg, META_KEY: {"non_plot_labels": [], "rtplot": {
        "session": _session, "generation": _generation, "view": _view,
        "revision": _ui_revision, "state": _ui_state, "values": _ui_values,
    }}}


def _accept_ack(event):
    global _server_capabilities, _source_epoch, _control_button_events, _grid_requests
    if event.get("session") is not None and (event.get("session"), event.get("generation")) != (_session, _generation):
        return False
    _server_capabilities = set(event.get("capabilities", []))
    epoch = event.get("source_epoch")
    if epoch != _source_epoch:
        _control_button_events = []
        _grid_requests = []
    _source_epoch = epoch
    return True


def _grid_request(event):
    return GridRequest(event.get("id"), event.get("x"), event.get("y"), event.get("request_id"))


def _current_event(event):
    if "ui_state_v1" not in _server_capabilities:
        return True
    return (event.get("session"), event.get("generation"), event.get("source_epoch")) == (_session, _generation, _source_epoch)


def _publish_ui_if_due(force=False):
    global _last_ui_publish
    if "ui_state_v1" not in _server_capabilities:
        return
    now = time.monotonic()
    if not force and now - _last_ui_publish < 1.0:
        return
    socket.send_string(SENDING_UI_STATE, zmq.SNDMORE)
    socket.send_json({"session": _session, "generation": _generation,
                      "revision": _ui_revision, "state": _ui_state, "values": _ui_values})
    _last_ui_publish = now


def set_ui_state(patch):
    """Patch control/section presentation state without reinitializing plots.

    None removes a property override (or all overrides for a target ID).
    Returns whether the merged state changed. Call poll_controls regularly
    while idle to maintain liveness and recover dropped presentation updates.
    """
    global _ui_state, _ui_revision
    if "ui_state_v1" not in _server_capabilities:
        raise RuntimeError("set_ui_state requires an acknowledged rtplot server >= 0.5.0; "
                           "disabled-state enforcement is unavailable")
    merged = merge_state(_ui_state, patch, _control_registry, _view)
    changed = merged != _ui_state
    if changed:
        _ui_state = merged
        _ui_revision += 1
    _publish_ui_if_due(force=changed)
    return changed


def server_capabilities():
    """Capabilities the browser server acknowledged at initialize_plots()."""
    return frozenset(_server_capabilities)


def _grid_info(control_id):
    info = _control_registry.get(control_id, {})
    if info.get("type") != "grid_picker":
        raise ValueError(f"Unknown grid picker ID: {control_id!r}")
    if "grid_picker_v1" not in _server_capabilities:
        raise RuntimeError("Grid pickers require rtplot browser server >= 0.8.0")
    return info


def _linked_value(control_id, value):
    info = _control_registry.get(control_id, {})
    kind = info.get("type")
    if kind == "dropdown" and value in info["options"]:
        return value
    if kind in ("text", "text_input") and isinstance(value, str):
        return value
    if kind == "display" and isinstance(value, (int, float, str)) and not isinstance(value, bool):
        return float(value) if not isinstance(value, str) else value
    raise ValueError(f"Linked value for {control_id!r} must suit a declared dropdown, text, "
                     "text_input or display control")


def _remember_linked(control_id, value):
    if control_id in _ui_values:
        _ui_values[control_id] = {"value": value, "revision": _ui_values[control_id]["revision"]}


def _normalize_cells(cells, info):
    if isinstance(cells, dict) and all(isinstance(k, tuple) and len(k) == 2 for k in cells):
        nested = {}
        for (x, y), cell in cells.items():
            nested.setdefault(x, {})[y] = dict(cell)
        return nested
    return cells


def set_grid_picker(control_id: str, x: str, y: str, *, active: bool = True, cells=None,
                    message: Optional[str] = None, request_id: Optional[str] = None,
                    values: Optional[dict] = None, ui_state: Optional[dict] = None):
    """Publish the application-confirmed grid selection (server >= 0.8.0).

    Emits no input events and never rebuilds plots. ``x``/``y`` are declared
    option IDs; ``active=False`` keeps them as remembered coordinates without
    marking a cell active (for example, while a reference is active).

    cells: optional full replacement of per-cell overrides, either
        ``{(x, y): {...}}`` or ``{x: {y: {...}}}`` with ``enabled``, ``busy``,
        ``reason`` and ``label``. None keeps the current overrides.
    message: status text shown under the grid; None keeps the current text.
    request_id: the GridRequest this update resolves (accepted or rejected).
        Viewers clear their pending marker when it matches.
    values: dropdown/text/text_input/display values that change together with
        this selection (for example, the method dropdown and readout).
    ui_state: additional set_ui_state()-style patch applied atomically.

    All parts reach every viewer in one update. Raises ValueError for undeclared
    IDs or invalid values; nothing is published in that case.
    """
    global _ui_state, _ui_revision
    info = _grid_info(control_id)
    entry = {"value": {"x": x, "y": y}, "active": active, "request": request_id}
    if cells is not None:
        entry["cells"] = _normalize_cells(cells, info)
    if message is not None:
        entry["message"] = message
    patch = deepcopy(ui_state) if ui_state is not None else {}
    if not isinstance(patch, dict):
        raise ValueError("ui_state must be a dictionary patch")
    controls = dict(patch.get("controls") or {})
    controls[control_id] = {**(controls.get(control_id) or {}), **entry}
    patch["controls"] = controls
    merged = merge_state(_ui_state, patch, _control_registry, _view)
    linked = {cid: _linked_value(cid, value) for cid, value in (values or {}).items()}
    # Every confirmation is a new revision, so identical repeated rejections
    # still resolve their requests.
    _ui_state = merged
    _ui_revision += 1
    for cid, value in linked.items():
        _ui_values[cid] = {"value": value, "revision": _ui_revision}
        if _control_registry[cid]["type"] in ("dropdown", "text_input"):
            # The server does not echo linked values; keep poll_controls() consistent.
            _control_values[cid] = value
    _publish_ui_if_due(force=True)


def grid_selection(control_id: str):
    """Return the confirmed (x, y, active) for a grid as last set by this application."""
    info = _control_registry.get(control_id, {})
    if info.get("type") != "grid_picker":
        raise ValueError(f"Unknown grid picker ID: {control_id!r}")
    state = _ui_state.get("controls", {}).get(control_id, {})
    value = state.get("value", info["default"])
    return value["x"], value["y"], state.get("active", info["active"])


def reject_grid_request(control_id: str, request_id: Optional[str], reason: str, *,
                        values: Optional[dict] = None, ui_state: Optional[dict] = None):
    """Resolve a request without changing the confirmed selection, showing ``reason``."""
    x, y, active = grid_selection(control_id)
    set_grid_picker(control_id, x, y, active=active, message=reason, request_id=request_id,
                    values=values, ui_state=ui_state)


def grid_cell_state(control_id: str, x: str, y: str):
    """Current merged per-cell override (enabled, busy, reason, label)."""
    return grid_cell(_ui_state, control_id, x, y)


def set_display(display_id: str, value):
    """Push a single display box value to the browser.

    Display boxes are read-only UI elements declared via a 'controls' row in
    initialize_plots(). Call this method from your loop to update their
    displayed value; the server rebroadcasts dirty values to all connected
    browsers at ~30 Hz.

    Accepts either numeric values (for 'display' elements) or strings
    (for 'text' elements). Everything else is coerced to str().
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        payload_value = float(value)
    else:
        payload_value = str(value)
    _remember_linked(str(display_id), payload_value)
    socket.send_string(SENDING_DISPLAY, zmq.SNDMORE)
    socket.send_json({"id": str(display_id), "value": payload_value})


def set_text_input(input_id: str, value):
    """Push a text_input control value to the browser and server state.

    This is the editable-control companion to set_display(). It updates
    declared 'text_input' controls without rebuilding the full plot config,
    and the server keeps the value as the current control state returned by
    poll_controls().
    """
    _remember_linked(str(input_id), str(value))
    socket.send_string(SENDING_TEXT_INPUT, zmq.SNDMORE)
    socket.send_json({"id": str(input_id), "value": str(value)})


def set_dropdown(control_id: str, value: str):
    """Select a declared option without rebuilding the layout (server >= 0.6.1)."""
    control = _control_registry.get(control_id, {})
    if control.get("type") != "dropdown" or value not in control["options"]:
        raise ValueError("set_dropdown requires a dropdown ID and a declared string value")
    if "dropdown_v1" not in _server_capabilities:
        raise RuntimeError("set_dropdown requires rtplot browser server >= 0.6.1")
    _remember_linked(control_id, value)
    socket.send_string(SENDING_TEXT_INPUT, zmq.SNDMORE)
    socket.send_json({"id": control_id, "value": value, "session": _session, "generation": _generation})


def set_dropdown_filter(control_id: str, visible_options=None):
    """Filter displayed declared options, preserving selection; None restores all."""
    if "dropdown_filter_v1" not in _server_capabilities:
        raise RuntimeError("Dropdown filtering requires an updated rtplot browser server")
    return set_ui_state({"controls": {control_id: {"visible_options": visible_options}}})


def poll_controls():
    """Drain the return channel non-blocking and return current control state.

    Returns a ControlState(values, buttons) where:
      - values: dict of latest control values keyed by id. Sliders/dials
        remain floats; text_input and dropdown controls remain strings.
      - buttons: list of button ids that fired since the previous poll
        (cleared after this call).
      - grid_requests (attribute): GridRequest(id, x, y, request_id) tuples
        received since the previous poll, in arrival order. Requests are not
        selections; confirm or reject each with set_grid_picker().

    Call this from your tight loop before computing the next sample.

    Also transparently handles ``resend_config`` requests from the server:
    if the server crashed and reconnected (or the user clicked the
    Reconnect button on a tab), it asks us to re-publish the cached
    initialize_plots() payload so the plot rewires without the user
    restarting their script. The request is consumed silently — the
    returned ControlState only ever contains control/button events.
    """
    global _control_button_events, _source_epoch, _last_control_poll, _grid_requests
    now = time.monotonic()
    stale_poll = "ui_state_v1" in _server_capabilities and now - _last_control_poll > 5.0
    _last_control_poll = now
    if stale_poll:
        # An idle/disconnected application's PULL socket can still hold actions
        # sent before the server detected the outage. Drain them without replay.
        _control_button_events = []
        _grid_requests = []
        _source_epoch = None
    _publish_ui_if_due(force=stale_poll)
    while True:
        try:
            event = control_socket.recv_json(flags=zmq.NOBLOCK)
        except zmq.Again:
            break
        except zmq.ZMQError:
            break
        evtype = event.get("type")
        if stale_poll and evtype in ("config_ack", "button", "slider", "text", "grid"):
            continue
        if evtype == "config_ack":
            _accept_ack(event)
            continue
        if evtype in ("button", "slider", "text", "grid") and not _current_event(event):
            continue
        if evtype == "button":
            _control_button_events.append(event.get("id"))
        elif evtype == "grid":
            _grid_requests.append(_grid_request(event))
        elif evtype == "slider":
            _control_values[event.get("id")] = float(event.get("value", 0.0))
        elif evtype == "text":
            _control_values[event.get("id")] = str(event.get("value", ""))
        elif evtype == "resend_config":
            if plot_desc_dict is not None:
                _control_button_events = []
                _grid_requests = []
                socket.send_string(SENDING_PLOT_UPDATE, zmq.SNDMORE)
                socket.send_json(_wire_config(plot_desc_dict))
                # Surface a one-line confirmation so the user can see in
                # their script log that the recovery handshake worked.
                # If they never see this after clicking Reconnect, the
                # PUSH/PULL channel back from the server isn't wired —
                # check that poll_controls() is actually being called.
                print("rtplot.client: resent cached initialize_plots() config")

    buttons, grid_requests = _control_button_events, _grid_requests
    _control_button_events, _grid_requests = [], []
    return ControlState(dict(_control_values), buttons, grid_requests)


def save_snapshot(path, server_url=None, animate=False, timeout=5.0):
    """Download a static HTML snapshot of the current plot to ``path``.

    The server exposes a ``/snapshot.html`` endpoint that renders the
    current plot state as a self-contained HTML file with uPlot's JS +
    CSS inlined plus the most recent window of trace data. Vendored KaTeX
    assets are also inlined, so LaTeX plot labels render offline. The result
    opens in any browser offline and looks pixel-identical to what the
    live tab was showing. Ideal for committing reproducible example
    previews to a repo or emailing a static "here's what I was seeing"
    artifact.

    Parameters
    ----------
    path : str
        Local filename to write the HTML to (e.g. ``"snapshot.html"``).
    server_url : str, optional
        Base URL of the rtplot browser server. Defaults to
        ``http://localhost:8050`` — adjust if you started the server
        with a non-default ``--port`` or you're snapshotting a remote
        server. Accepts with or without scheme / trailing slash.
    animate : bool, optional
        If True, the snapshot HTML also embeds a small replay loop so
        the plot keeps scrolling smoothly in the browser (useful for
        gallery previews that benefit from visible motion).
    timeout : float, optional
        Seconds to wait for the HTTP GET to complete. Default 5.0.

    Returns
    -------
    str
        The absolute path the snapshot was written to.
    """
    import os as _os
    from urllib.request import urlopen as _urlopen

    base = server_url or "http://localhost:8050"
    base = base.strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        base = "http://" + base
    url = base + "/snapshot.html" + ("?animate=1" if animate else "")

    with _urlopen(url, timeout=timeout) as resp:  # noqa: S310 — local HTTP to our own server
        body = resp.read()
    abs_path = _os.path.abspath(path)
    with open(abs_path, "wb") as fh:
        fh.write(body)
    return abs_path

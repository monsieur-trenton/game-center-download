"""Static vector controller guide, redrawn only when a calibration step changes."""
import math

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

INK = (0.09, 0.11, 0.20)
WHITE = (0.98, 0.97, 0.94)
MUTED = (0.70, 0.76, 0.86)
YELLOW = (1.0, 0.86, 0.39)
MINT = (0.61, 0.87, 0.77)
CORAL = (0.99, 0.57, 0.49)
BLUE = (0.57, 0.78, 0.94)

GUIDANCE = {
    "identify": ("Find your controller", "Press any face button.", "Match physical positions", "on your controller."),
    "up": ("Move up", "D-pad or left stick", "Push toward the top.", "Then release to center."),
    "down": ("Move down", "D-pad or left stick", "Push toward the bottom.", "Then release to center."),
    "left": ("Move left", "D-pad or left stick", "Push toward the left.", "Then release to center."),
    "right": ("Move right", "D-pad or left stick", "Push toward the right.", "Then release to center."),
    "select": ("Select", "Bottom face button", "Press the lowest button", "in the four-button cluster."),
    "back": ("Back", "Right face button", "Press the rightmost button", "in the four-button cluster."),
    "menu": ("Menu", "Start / menu button", "Usually near the center.", "Match its actual label."),
}


def rounded(cr, x, y, width, height, radius):
    cr.new_sub_path()
    for cx, cy, start in ((x + width - radius, y + radius, -math.pi / 2),
                           (x + width - radius, y + height - radius, 0),
                           (x + radius, y + height - radius, math.pi / 2),
                           (x + radius, y + radius, math.pi)):
        cr.arc(cx, cy, radius, start, start + math.pi / 2)
    cr.close_path()


def text(cr, value, x, y, size=18, color=WHITE, bold=False, center=False):
    cr.select_font_face("Sans", 0, int(bold))
    cr.set_font_size(size)
    cr.set_source_rgb(*color)
    if center:
        extents = cr.text_extents(value)
        x -= extents.width / 2 + extents.x_bearing
    cr.move_to(x, y)
    cr.show_text(value)


def outline(cr, color, active=False):
    cr.set_source_rgb(*color)
    cr.fill_preserve()
    cr.set_source_rgb(*(WHITE if active else (0.43, 0.50, 0.63)))
    cr.set_line_width(3 if active else 1.5)
    cr.stroke()


def draw_controller(cr, width, height, action="overview", completed=()):
    """Generic front view: no vendor layout, button numbering or Guide assumed."""
    cr.save()
    scale = min(width / 940, height / 330)
    cr.translate((width - 940 * scale) / 2, (height - 330 * scale) / 2)
    cr.scale(scale, scale)
    overview = action == "overview"
    directions = ("up", "down", "left", "right")
    normal = (0.13, 0.17, 0.27)
    # Cable and a familiar twin-grip silhouette are visual orientation cues only.
    cr.set_source_rgb(*MUTED)
    cr.set_line_width(5)
    cr.move_to(300, 20)
    cr.line_to(300, 63)
    cr.stroke()
    cr.move_to(175, 70)
    cr.curve_to(139, 45, 99, 66, 83, 109)
    cr.line_to(43, 257)
    cr.curve_to(35, 286, 63, 307, 84, 284)
    cr.line_to(143, 229)
    cr.line_to(457, 229)
    cr.line_to(516, 284)
    cr.curve_to(537, 307, 565, 286, 557, 257)
    cr.line_to(517, 109)
    cr.curve_to(501, 66, 461, 45, 425, 70)
    cr.close_path()
    outline(cr, (0.20, 0.26, 0.39))
    # D-pad arms, with an outline as well as color for the current direction.
    for direction, x, y in (("up", 136, 93), ("down", 136, 148),
                             ("left", 108, 121), ("right", 163, 121)):
        active = overview or action == direction
        rounded(cr, x, y, 27, 27, 5)
        outline(cr, MINT if active else normal, active)
    rounded(cr, 136, 121, 27, 27, 4)
    outline(cr, normal)
    # Sticks. The left stick is the supported navigation alternative.
    for x in (230, 370):
        active = x == 230 and (overview or action in directions)
        cr.arc(x, 216, 36, 0, math.tau)
        outline(cr, MINT if active else normal, active)
        cr.arc(x, 216, 21, 0, math.tau)
        outline(cr, normal)
        if active and not overview:
            dx, dy = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}[action]
            cr.move_to(x + dx * 29, 216 + dy * 29)
            cr.line_to(x + dx * 12 - dy * 8, 216 + dy * 12 + dx * 8)
            cr.line_to(x + dx * 12 + dy * 8, 216 + dy * 12 - dx * 8)
            cr.close_path()
            cr.set_source_rgb(*WHITE)
            cr.fill()
    # Four unlabeled face buttons: physical position, never Xbox lettering.
    for position, x, y in (("top", 450, 96), ("left", 414, 132),
                            ("right", 486, 132), ("bottom", 450, 168)):
        active = (action == "identify" or (position == "bottom" and (overview or action == "select"))
                  or (position == "right" and (overview or action == "back")))
        color = CORAL if position == "right" else YELLOW
        cr.arc(x, y, 17, 0, math.tau)
        outline(cr, color if active else normal, active)
    # Center buttons; Start is illustrative because placement varies by model.
    for x, label, active in ((251, "", False), (326, "Start", overview or action == "menu")):
        rounded(cr, x, 115, 48, 21, 8)
        outline(cr, BLUE if active else normal, active)
        text(cr, label, x + 24, 105, 14, WHITE if active else MUTED, center=True)
    if action == "select":
        text(cr, "Select", 450, 210, 16, YELLOW, bold=True, center=True)
    elif action == "back":
        text(cr, "Back", 531, 167, 16, CORAL, bold=True, center=True)
    # Text stays to the right of the diagram, never over the controls.
    if action == "game":
        for label, x, y in (("Top", 450, 69), ("Left", 370, 135), ("Right", 536, 135), ("Bottom", 450, 207)):
            text(cr, label, x, y, 15, WHITE, center=True)
        text(cr, "Physical positions", 605, 64, 24, bold=True)
        bindings = [row for row in completed if row.startswith(("Bottom face", "Right face", "Left face", "Top face"))]
        for index, row in enumerate(bindings[:4]):
            text(cr, row, 605, 107 + index * 35, 18, WHITE)
        if not bindings:
            text(cr, "See the current profile below.", 605, 111, 18, MUTED)
    elif overview:
        text(cr, "Your home controls", 610, 67, 25, bold=True)
        for index, (label, color) in enumerate((("D-pad / left stick: move", MINT),
                                                 ("Bottom face: Select", YELLOW),
                                                 ("Right face: Back", CORAL),
                                                 ("Start: open menu", BLUE))):
            text(cr, label, 610, 113 + index * 39, 20, color)
    else:
        title, subtitle, hint1, hint2 = GUIDANCE.get(action, GUIDANCE["identify"])
        text(cr, title, 610, 78, 27, YELLOW, bold=True)
        text(cr, subtitle, 610, 122, 22, bold=True)
        text(cr, hint1, 610, 169, 18, MUTED)
        text(cr, hint2, 610, 197, 18, MUTED)
        text(cr, f"{len(completed)} of 7 actions mapped", 610, 249, 18, MINT)
    text(cr, "Front view · match positions; controller shapes and labels can differ", 470, 319,
         15, MUTED, center=True)
    cr.restore()


class ControllerDiagram(Gtk.DrawingArea):
    def __init__(self, action="overview", completed=()):
        super().__init__()
        self.action = action
        self.completed = tuple(completed)
        self.set_size_request(-1, 300)
        self.connect("draw", self.draw)
        self.update_accessibility()

    def set_step(self, action, completed=()):
        completed = tuple(completed)
        if (action, completed) != (self.action, self.completed):
            self.action, self.completed = action, completed
            self.update_accessibility()
            self.queue_draw()

    def update_accessibility(self):
        description = "Controller front view. " + ("D-pad or left stick to move, bottom face to select, right face to go back, Start for menu."
                      if self.action == "overview" else ". ".join(GUIDANCE.get(self.action, GUIDANCE["identify"])))
        self.get_accessible().set_name("Controller front view with face buttons labeled by position." if self.action == "game" else description)

    def draw(self, widget, cr):
        draw_controller(cr, widget.get_allocated_width(), widget.get_allocated_height(), self.action, self.completed)
        return False

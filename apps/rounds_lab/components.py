"""Shared forms for fixed fixture labels and calculated values only."""


def choice(fields, name, allowed):
    values = fields.get(name, [])
    if len(values) != 1 or values[0] not in allowed:
        raise ValueError("Invalid selection.")
    return values[0]


def button(label, action, kind="primary"):
    icon = '<span aria-hidden="true">→</span>' if kind == "tile" else ""
    return f'<button name="action" value="{action}" class="{kind}">{label}{icon}</button>'


def toolbar(content):
    return f'<section class="controls">{content}</section>'


def grid(content):
    return f'<div class="grid">{content}</div>'


def title(eyebrow, heading, intro):
    return f'<div class="eyebrow">{eyebrow}</div><h1>{heading}</h1><p>{intro}</p>'


def metric(label, value):
    return f'<div class="metric"><small>{label}</small><strong>{value}</strong></div>'


def line(name, value):
    return f'<div class="line"><span>{name}</span><b>{value}</b></div>'


def panel(heading, content):
    return f"<section><h2>{heading}</h2>{content}</section>"


def check(name, ref, text, detail, checked=False):
    attr = "checked" if checked else ""
    return (f'<label class="check"><input type="checkbox" name="{name}" value="{ref}" '
            f'aria-label="{text}" {attr}><b>{text}</b><span>{detail}</span></label>')


def select(name, label, options, current, suffix=""):
    items = "".join(f'<option value="{k}" {"selected" if current == k else ""}>'
                    f'{str(k).capitalize()}{suffix}</option>' for k in options)
    return f'<label>{label}<select name="{name}">{items}</select></label>'


def dropdown(name, label, choices, current=None):
    options = "".join(f'<option value="{key}" {"selected" if key == current else ""}>{text}</option>'
                      for key, text in choices.items())
    return f'<label>{label}<select name="{name}">{options}</select></label>'

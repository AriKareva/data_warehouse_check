from nicegui import ui


def theme():
    ui.dark_mode().enable()
    ui.colors(primary="#82dbc6", secondary="#99abda", negative="#d26171", dark="#1c2027")
    ui.add_css("""
    body.body--dark {background:#15181e;color:#e9edf3;font-family:Inter,Arial,sans-serif}
    .nicegui-content {padding:0;gap:0}
    .q-drawer,.q-header {background:#111419!important;color:#e9edf3}
    .q-header {background:#15181e!important;border-bottom:1px solid #262b33}
    .q-drawer {border-color:#292e36!important}
    .q-btn {text-transform:none;letter-spacing:0;border-radius:10px;font-weight:500}
    .q-btn.bg-primary {color:#10231f!important}
    .q-btn .q-icon {font-size:19px}
    .q-field--outlined .q-field__control {border-radius:10px}
    .q-field--dark .q-field__label,.muted {color:#9ca7b7}
    .q-card,.q-menu,.q-uploader {background:#1d2129!important;border:1px solid #323843}
    .q-card {border-radius:17px!important;padding:23px;gap:14px}
    .q-dialog .q-card {width:540px;max-width:95vw}
    .brand {font-size:19px;font-weight:650;letter-spacing:-.5px}
    .mini {font-size:11px;letter-spacing:1.5px;color:#939eaf;font-weight:600}
    .rail {height:100%;padding:19px 14px;gap:10px;flex-wrap:nowrap}
    .railbtn {width:100%;justify-content:start;padding:9px 11px;color:#c6ceda}
    .railbtn .q-btn__content {justify-content:flex-start;flex-wrap:nowrap;min-width:0}
    .railbtn .block {overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .active {background:#242e32;color:#9ee3d2}
    .centercol {width:min(790px,93vw);max-width:100%;margin:auto;gap:20px}
    .welcome {font-size:clamp(26px,4vw,37px);font-weight:550;letter-spacing:-1.1px}
    .composer {background:#20252d;border:1px solid #3a424e;border-radius:22px;
        padding:14px 17px;gap:8px;box-shadow:0 12px 40px #0002}
    .composer:focus-within {border-color:#619889}
    .composer textarea {font-size:16px;line-height:1.55;max-height:24vh;overflow:auto!important}
    .quick {border:1px solid #333a46;color:#c5cedc;border-radius:14px}
    .quick:hover {border-color:#72968e}
    .bubble {align-self:flex-end;background:#28343a;padding:13px 18px;border-radius:18px 18px 4px 18px;
        white-space:pre-wrap;max-width:88%;overflow-wrap:anywhere}
    .raw {white-space:pre-wrap;overflow-wrap:anywhere;width:100%;font:13px/1.65 monospace;
        background:#11151b;color:#c7dedb;padding:14px;border-radius:11px;max-height:55vh;overflow:auto}
    .q-expansion-item {width:100%;min-width:0}
    .q-expansion-item__content {padding:8px;display:flex;flex-direction:column;gap:12px}
    .q-item {border-radius:10px}
    .q-table__container {width:100%;max-width:100%}
    .q-tab {text-transform:none}
    """)


def field(label, value="", **options):
    return ui.input(label, value=value, **options).props("dense outlined").classes("w-full")


def select(label, options, value=None, **kwargs):
    return ui.select(options, label=label, value=value, **kwargs).props("outlined dense").classes("w-full")


def area(label, value=""):
    return ui.textarea(label, value=value).props("outlined dense autogrow").classes("w-full")


def brand():
    with ui.row().classes("items-center gap-2"):
        ui.icon("stacked_line_chart", size="28px", color="primary")
        ui.label("Fin Agent").classes("brand")

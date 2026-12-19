"""
程序的原生窗口（WinForms + WebView2，WebView2 是 Windows 自带的 Edge 内核）。
左边是控制台，右边内嵌 ChatGPT；两边都一直显示着，ChatGPT 页面才会正常渲染回复。
ChatGPT 那一侧开了本机调试端口，core.CdpWindow 通过它让 Playwright 来操作页面。
"""

import os
import socket

import clr
import webview  # 只用它自带的 WebView2 组件（DLL），不用它的窗口

LIB = os.path.join(os.path.dirname(webview.__file__), "lib")
os.environ["PATH"] = os.path.join(LIB, "runtimes", "win-x64", "native") + os.pathsep + os.environ["PATH"]
clr.AddReference("System.Windows.Forms")
clr.AddReference("System.Drawing")
clr.AddReference(os.path.join(LIB, "Microsoft.Web.WebView2.Core.dll"))
clr.AddReference(os.path.join(LIB, "Microsoft.Web.WebView2.WinForms.dll"))

from System import Action, Uri  # noqa: E402
from System.Diagnostics import Process, ProcessStartInfo  # noqa: E402
from System.Drawing import Icon, Size  # noqa: E402
from System.Threading import ApartmentState, Thread, ThreadStart  # noqa: E402
from System.Windows.Forms import (Application, DockStyle, Form, FormWindowState,  # noqa: E402
                                  Orientation, SplitContainer)
from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties, WebView2  # noqa: E402


def free_port(start=9223):
    for port in range(start, start + 100):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("找不到可用的调试端口")


class Shell:
    def __init__(self, console_url, gpt_url, profile_dir, cdp_port, icon_path, on_closed):
        self.console_url = console_url
        self.gpt_url = gpt_url
        self.profile_dir = str(profile_dir)
        self.cdp_port = cdp_port
        self.icon_path = icon_path
        self.on_closed = on_closed
        self.form = None

    def _view(self, url, external_links=False):
        v = WebView2()
        v.Dock = DockStyle.Fill
        props = CoreWebView2CreationProperties()
        props.UserDataFolder = self.profile_dir
        # 两个视图共用一个浏览器进程，所以参数必须一致
        props.AdditionalBrowserArguments = (
            f"--remote-debugging-port={self.cdp_port} "
            "--disable-features=CalculateNativeWinOcclusion "
            "--disable-backgrounding-occluded-windows --disable-renderer-backgrounding")
        v.CreationProperties = props
        if external_links:  # 控制台里点的外部链接（如 NapCat 后台）用系统浏览器打开
            def on_ready(sender, args):
                if args.IsSuccess:
                    v.CoreWebView2.NewWindowRequested += self._open_external
            v.CoreWebView2InitializationCompleted += on_ready
        v.Source = Uri(url)
        return v

    @staticmethod
    def _open_external(sender, args):
        args.Handled = True
        info = ProcessStartInfo(args.Uri)
        info.UseShellExecute = True
        Process.Start(info)

    def _run(self):
        form = Form()
        self.form = form
        form.Text = "GPT ⇄ QQ 中继"
        form.Size = Size(1600, 980)
        if self.icon_path and os.path.exists(self.icon_path):
            form.Icon = Icon(self.icon_path)
        split = SplitContainer()
        split.Dock = DockStyle.Fill
        split.Orientation = Orientation.Vertical
        split.SplitterWidth = 6
        split.Panel1MinSize = 380
        split.Panel1.Controls.Add(self._view(self.console_url, external_links=True))
        split.Panel2.Controls.Add(self._view(self.gpt_url))
        form.Controls.Add(split)

        def on_load(sender, args):
            split.SplitterDistance = int(form.ClientSize.Width * 0.42)
        form.Load += on_load
        form.FormClosed += lambda sender, args: self.on_closed()
        Application.EnableVisualStyles()
        Application.Run(form)

    def run(self):
        """在 STA 线程里跑窗口（WinForms/WebView2 要求），阻塞到窗口关闭。"""
        t = Thread(ThreadStart(self._run))
        t.SetApartmentState(ApartmentState.STA)
        t.Start()
        t.Join()

    def _ui(self, fn):
        if self.form and not self.form.IsDisposed:
            self.form.BeginInvoke(Action(fn))

    def focus(self):
        def fn():
            if self.form.WindowState == FormWindowState.Minimized:
                self.form.WindowState = FormWindowState.Normal
            self.form.Activate()
        self._ui(fn)

    def close(self):
        self._ui(lambda: self.form.Close())

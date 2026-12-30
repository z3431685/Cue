using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Cue")]
[assembly: AssemblyDescription("Cue Desktop System Tray Service")]
[assembly: AssemblyCompany("Mukicheung")]
[assembly: AssemblyProduct("Cue")]
[assembly: AssemblyVersion("2.1.1.0")]
[assembly: AssemblyFileVersion("2.1.1.0")]

namespace CueTrayApp
{
    internal static class NativeMethods
    {
        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool SetInformationJobObject(
            IntPtr hJob,
            int JobObjectInfoClass,
            ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION lpJobObjectInfo,
            uint cbJobObjectInfoLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool CloseHandle(IntPtr hObject);

        public const int JobObjectExtendedLimitInformation = 9;
        public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct IO_COUNTERS
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }
    }

    internal sealed class ModernMenuColorTable : ProfessionalColorTable
    {
        private readonly bool _dark;

        public ModernMenuColorTable(bool dark)
        {
            _dark = dark;
            UseSystemColors = false;
        }

        public Color SurfaceColor
        {
            get { return _dark ? Color.FromArgb(30, 30, 34) : Color.FromArgb(250, 250, 252); }
        }

        public Color HoverColor
        {
            get { return _dark ? Color.FromArgb(48, 50, 58) : Color.FromArgb(234, 237, 243); }
        }

        public Color BorderLineColor
        {
            get { return _dark ? Color.FromArgb(58, 60, 68) : Color.FromArgb(216, 220, 228); }
        }

        public Color TextPrimary
        {
            get { return _dark ? Color.FromArgb(242, 243, 247) : Color.FromArgb(24, 25, 28); }
        }

        public Color TextMuted
        {
            get { return _dark ? Color.FromArgb(142, 145, 156) : Color.FromArgb(126, 130, 140); }
        }

        public override Color ToolStripDropDownBackground { get { return SurfaceColor; } }
        public override Color ImageMarginGradientBegin { get { return SurfaceColor; } }
        public override Color ImageMarginGradientMiddle { get { return SurfaceColor; } }
        public override Color ImageMarginGradientEnd { get { return SurfaceColor; } }
        public override Color MenuBorder { get { return BorderLineColor; } }
        public override Color MenuItemBorder { get { return HoverColor; } }
        public override Color MenuItemSelected { get { return HoverColor; } }
        public override Color MenuItemSelectedGradientBegin { get { return HoverColor; } }
        public override Color MenuItemSelectedGradientEnd { get { return HoverColor; } }
        public override Color SeparatorDark { get { return BorderLineColor; } }
        public override Color SeparatorLight { get { return Color.Transparent; } }
        public override Color CheckBackground { get { return Color.Transparent; } }
        public override Color CheckSelectedBackground { get { return Color.Transparent; } }
        public override Color CheckPressedBackground { get { return Color.Transparent; } }
    }

    internal sealed class ModernMenuRenderer : ToolStripProfessionalRenderer
    {
        private readonly ModernMenuColorTable _palette;

        public ModernMenuRenderer(ModernMenuColorTable palette)
            : base(palette)
        {
            _palette = palette;
            RoundedEdges = false;
        }

        protected override void OnRenderMenuItemBackground(ToolStripItemRenderEventArgs e)
        {
            Rectangle rc = new Rectangle(4, 1, e.Item.Width - 8, e.Item.Height - 2);
            if (e.Item.Enabled && e.Item.Selected)
            {
                using (SolidBrush br = new SolidBrush(_palette.HoverColor))
                {
                    e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                    FillRoundedRect(e.Graphics, br, rc, 5);
                }
            }
        }

        protected override void OnRenderItemText(ToolStripItemTextRenderEventArgs e)
        {
            e.TextColor = e.Item.Enabled ? _palette.TextPrimary : _palette.TextMuted;
            base.OnRenderItemText(e);
        }

        protected override void OnRenderItemCheck(ToolStripItemImageRenderEventArgs e)
        {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            using (Pen pen = new Pen(_palette.TextPrimary, 1.8f))
            {
                pen.StartCap = LineCap.Round;
                pen.EndCap = LineCap.Round;
                pen.LineJoin = LineJoin.Round;
                int cx = e.ImageRectangle.Left + e.ImageRectangle.Width / 2;
                int cy = e.ImageRectangle.Top + e.ImageRectangle.Height / 2;
                Point[] pts = new Point[]
                {
                    new Point(cx - 4, cy),
                    new Point(cx - 1, cy + 3),
                    new Point(cx + 5, cy - 4)
                };
                e.Graphics.DrawLines(pen, pts);
            }
        }

        protected override void OnRenderSeparator(ToolStripSeparatorRenderEventArgs e)
        {
            int y = e.Item.Height / 2;
            using (Pen pen = new Pen(_palette.BorderLineColor, 1f))
            {
                e.Graphics.DrawLine(pen, 12, y, e.Item.Width - 12, y);
            }
        }

        private static void FillRoundedRect(Graphics g, Brush brush, Rectangle r, int radius)
        {
            int d = radius * 2;
            using (GraphicsPath gp = new GraphicsPath())
            {
                gp.AddArc(r.X, r.Y, d, d, 180, 90);
                gp.AddArc(r.Right - d, r.Y, d, d, 270, 90);
                gp.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
                gp.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
                gp.CloseFigure();
                g.FillPath(brush, gp);
            }
        }
    }

    internal sealed class CueApplicationContext : ApplicationContext
    {
        private const string RunRegistryKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string RunValueName = "Cue";

        private readonly SynchronizationContext _uiContext;
        private readonly NotifyIcon _notifyIcon;
        private readonly ContextMenuStrip _menu;
        private readonly ToolStripMenuItem _statusItem;
        private readonly ToolStripMenuItem _openUiItem;
        private readonly ToolStripMenuItem _autoStartItem;
        private readonly ToolStripMenuItem _openDataDirItem;
        private readonly ToolStripMenuItem _restartItem;
        private readonly ToolStripMenuItem _exitItem;

        private readonly EventWaitHandle _reopenEvent;
        private RegisteredWaitHandle _reopenWaitRegistration;

        private readonly object _procLock = new object();
        private readonly object _logLock = new object();

        private IntPtr _jobHandle;
        private Process _backendProc;
        private int _activePort;
        private readonly bool _portForced;
        private bool _silentStartup;
        private bool _openBrowserWhenReady;
        private volatile bool _isReady;
        private volatile bool _isExiting;
        private volatile bool _isRestarting;

        private readonly string _exePath;
        private readonly string _exeDir;
        private readonly string _dataDir;
        private readonly string _primaryLogFile;
        private readonly string _mirrorLogFile;

        public CueApplicationContext(int initialPort, bool portForced, bool silentStartup, EventWaitHandle reopenEvent)
        {
            _uiContext = SynchronizationContext.Current ?? new WindowsFormsSynchronizationContext();
            _activePort = initialPort;
            _portForced = portForced;
            _silentStartup = silentStartup;
            _openBrowserWhenReady = !silentStartup;
            _reopenEvent = reopenEvent;

            string asmLoc = Assembly.GetExecutingAssembly().Location;
            _exePath = !string.IsNullOrWhiteSpace(asmLoc) ? asmLoc : Application.ExecutablePath;
            _exeDir = Path.GetDirectoryName(_exePath) ?? AppDomain.CurrentDomain.BaseDirectory;
            try
            {
                string rtDir = Path.Combine(_exeDir, "runtime");
                if (Directory.Exists(rtDir))
                {
                    FileAttributes attr = File.GetAttributes(rtDir);
                    if ((attr & FileAttributes.Hidden) == 0)
                    {
                        File.SetAttributes(rtDir, attr | FileAttributes.Hidden);
                    }
                }
            }
            catch
            {
            }
            _dataDir = ResolveDataDirectory();
            _primaryLogFile = PrepareLogFile(Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                @"Cue\logs\cue.log"));
            _mirrorLogFile = PrepareLogFile(Path.Combine(_dataDir, @"logs\cue.log"));

            InitJobObject();

            bool darkTheme = IsWindowsDarkMode();
            ModernMenuColorTable palette = new ModernMenuColorTable(darkTheme);
            _menu = new ContextMenuStrip();
            _menu.Renderer = new ModernMenuRenderer(palette);
            _menu.Font = CreateMenuFont();
            _menu.ShowImageMargin = true;
            _menu.Padding = new Padding(4, 6, 4, 6);
            _menu.Opening += OnMenuOpening;

            _statusItem = CreateMenuItem("Cue · 正在启动…", null);
            _statusItem.Enabled = false;

            _openUiItem = CreateMenuItem("打开 Cue 主界面", OnOpenMainUiClick);
            _autoStartItem = CreateMenuItem("开机自动启动", OnToggleAutoStartClick);
            _openDataDirItem = CreateMenuItem("打开数据与日志目录", OnOpenDataDirClick);
            _restartItem = CreateMenuItem("重启后台服务", OnRestartBackendClick);
            _exitItem = CreateMenuItem("退出 Cue", OnExitClick);

            _menu.Items.Add(_statusItem);
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add(_openUiItem);
            _menu.Items.Add(_autoStartItem);
            _menu.Items.Add(_openDataDirItem);
            _menu.Items.Add(_restartItem);
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add(_exitItem);

            _notifyIcon = new NotifyIcon();
            _notifyIcon.Icon = LoadEmbeddedIcon();
            _notifyIcon.Text = "Cue · 正在启动…";
            _notifyIcon.ContextMenuStrip = _menu;
            _notifyIcon.MouseClick += OnTrayMouseClick;
            _notifyIcon.DoubleClick += OnTrayDoubleClick;
            _notifyIcon.Visible = true;

            if (_reopenEvent != null)
            {
                _reopenWaitRegistration = ThreadPool.RegisterWaitForSingleObject(
                    _reopenEvent,
                    new WaitOrTimerCallback(OnExternalReopenSignaled),
                    null,
                    -1,
                    false);
            }

            Application.ApplicationExit += OnApplicationExit;
            StartBackendAsync(false);
        }

        private static Font CreateMenuFont()
        {
            try
            {
                return new Font("Microsoft YaHei UI", 9.25f, FontStyle.Regular, GraphicsUnit.Point);
            }
            catch
            {
                return SystemFonts.MenuFont;
            }
        }

        private static ToolStripMenuItem CreateMenuItem(string text, EventHandler handler)
        {
            ToolStripMenuItem item = new ToolStripMenuItem(text);
            item.Padding = new Padding(6, 5, 14, 5);
            if (handler != null)
            {
                item.Click += handler;
            }
            return item;
        }

        private static bool IsWindowsDarkMode()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(
                    @"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"))
                {
                    if (key != null)
                    {
                        object val = key.GetValue("AppsUseLightTheme");
                        if (val is int)
                        {
                            return ((int)val) == 0;
                        }
                    }
                }
            }
            catch
            {
            }
            return true;
        }

        private Icon LoadEmbeddedIcon()
        {
            try
            {
                Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("Cue.Icon.ico");
                if (s != null)
                {
                    Size sz = SystemInformation.SmallIconSize;
                    return new Icon(s, sz);
                }
            }
            catch
            {
            }
            try
            {
                Icon extracted = Icon.ExtractAssociatedIcon(_exePath);
                if (extracted != null)
                {
                    return extracted;
                }
            }
            catch
            {
            }
            return SystemIcons.Application;
        }

        private static string ResolveDataDirectory()
        {
            string envData = Environment.GetEnvironmentVariable("CINEBRIDGE_DATA");
            if (!string.IsNullOrWhiteSpace(envData))
            {
                try
                {
                    Directory.CreateDirectory(envData);
                    return envData;
                }
                catch
                {
                }
            }

            string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string defaultDir = Path.Combine(userProfile, @".local\share\cinebridge");
            try
            {
                Directory.CreateDirectory(defaultDir);
                return defaultDir;
            }
            catch
            {
                string fallback = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "Cue");
                try { Directory.CreateDirectory(fallback); } catch { }
                return fallback;
            }
        }

        private static string PrepareLogFile(string path)
        {
            try
            {
                string dir = Path.GetDirectoryName(path);
                if (!string.IsNullOrEmpty(dir))
                {
                    Directory.CreateDirectory(dir);
                }
                if (File.Exists(path))
                {
                    FileInfo fi = new FileInfo(path);
                    if (fi.Length > 5 * 1024 * 1024)
                    {
                        string bak = path + ".1";
                        if (File.Exists(bak)) { File.Delete(bak); }
                        File.Move(path, bak);
                    }
                }
                return path;
            }
            catch
            {
                return null;
            }
        }

        private void WriteLog(string line)
        {
            if (string.IsNullOrEmpty(line)) return;
            string stamped = string.Format("[{0:yyyy-MM-dd HH:mm:ss}] {1}{2}", DateTime.Now, line, Environment.NewLine);
            lock (_logLock)
            {
                AppendSafe(_primaryLogFile, stamped);
                if (!string.Equals(_primaryLogFile, _mirrorLogFile, StringComparison.OrdinalIgnoreCase))
                {
                    AppendSafe(_mirrorLogFile, stamped);
                }
            }
        }

        private static void AppendSafe(string file, string content)
        {
            if (string.IsNullOrEmpty(file)) return;
            try
            {
                File.AppendAllText(file, content, Encoding.UTF8);
            }
            catch
            {
            }
        }

        private void InitJobObject()
        {
            try
            {
                _jobHandle = NativeMethods.CreateJobObjectW(IntPtr.Zero, null);
                if (_jobHandle != IntPtr.Zero)
                {
                    NativeMethods.JOBOBJECT_EXTENDED_LIMIT_INFORMATION info =
                        new NativeMethods.JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
                    info.BasicLimitInformation.LimitFlags = NativeMethods.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                    uint len = (uint)Marshal.SizeOf(typeof(NativeMethods.JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
                    bool ok = NativeMethods.SetInformationJobObject(
                        _jobHandle,
                        NativeMethods.JobObjectExtendedLimitInformation,
                        ref info,
                        len);
                    WriteLog("JobObject initialized (KILL_ON_JOB_CLOSE=" + ok + ")");
                }
            }
            catch (Exception ex)
            {
                WriteLog("JobObject init error: " + ex.Message);
            }
        }

        private string LocatePythonExecutable()
        {
            string bundled = Path.Combine(_exeDir, @"runtime\python.exe");
            if (File.Exists(bundled))
            {
                return bundled;
            }

            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string legacyLocalVenv = Path.Combine(localAppData, @"Cue\venv\Scripts\python.exe");
            if (File.Exists(legacyLocalVenv))
            {
                return legacyLocalVenv;
            }

            string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string legacyHomeVenv = Path.Combine(userProfile, @"Cue\.venv-cue\Scripts\python.exe");
            if (File.Exists(legacyHomeVenv))
            {
                return legacyHomeVenv;
            }

            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? string.Empty;
            string[] dirs = pathEnv.Split(new char[] { ';' }, StringSplitOptions.RemoveEmptyEntries);
            for (int i = 0; i < dirs.Length; i++)
            {
                string d = dirs[i].Trim();
                if (d.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    continue;
                }
                try
                {
                    string candidate = Path.Combine(d, "python.exe");
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
                catch
                {
                }
            }
            return null;
        }

        private static bool CheckCueHealth(int port)
        {
            HttpWebResponse resp = null;
            StreamReader sr = null;
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(
                    string.Format("http://127.0.0.1:{0}/healthz", port));
                req.Proxy = null;
                req.Timeout = 1500;
                req.ReadWriteTimeout = 1500;
                req.KeepAlive = false;
                resp = (HttpWebResponse)req.GetResponse();
                if ((int)resp.StatusCode != 200)
                {
                    return false;
                }
                sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8);
                string body = sr.ReadToEnd();
                return body != null && body.IndexOf("\"Cue\"", StringComparison.Ordinal) >= 0;
            }
            catch
            {
                return false;
            }
            finally
            {
                if (sr != null) { try { sr.Close(); } catch { } }
                if (resp != null) { try { resp.Close(); } catch { } }
            }
        }

        private static bool IsPortInUse(int port)
        {
            System.Net.Sockets.TcpClient client = new System.Net.Sockets.TcpClient();
            try
            {
                IAsyncResult ar = client.BeginConnect("127.0.0.1", port, null, null);
                if (!ar.AsyncWaitHandle.WaitOne(250, false))
                {
                    return false;
                }
                client.EndConnect(ar);
                return true;
            }
            catch
            {
                return false;
            }
            finally
            {
                try { client.Close(); } catch { }
            }
        }

        private void UpdateUiStatus(string menuTitle, string tooltipText)
        {
            _uiContext.Post(delegate(object state)
            {
                if (_isExiting) return;
                _statusItem.Text = menuTitle;
                string tip = tooltipText ?? menuTitle;
                if (tip.Length > 63)
                {
                    tip = tip.Substring(0, 63);
                }
                _notifyIcon.Text = tip;
            }, null);
        }

        private void StartBackendAsync(bool forceRestart)
        {
            Thread worker = new Thread(delegate()
            {
                RunBackendLifecycle(forceRestart);
            });
            worker.IsBackground = true;
            worker.Name = "CueBackendSupervisor";
            worker.Start();
        }

        private void RunBackendLifecycle(bool forceRestart)
        {
            if (_isExiting) return;

            if (forceRestart)
            {
                _isRestarting = true;
                UpdateUiStatus("Cue · 正在重启…", "Cue · 正在重启…");
                StopBackendProcess();
                for (int i = 0; i < 15; i++)
                {
                    if (!IsPortInUse(_activePort)) break;
                    Thread.Sleep(150);
                }
                _isRestarting = false;
            }
            else
            {
                UpdateUiStatus("Cue · 正在启动…", "Cue · 正在启动…");
            }

            if (!forceRestart && CheckCueHealth(_activePort))
            {
                _isReady = true;
                string runningText = string.Format("Cue · 运行中 (127.0.0.1:{0})", _activePort);
                UpdateUiStatus(runningText, runningText);
                WriteLog("Attached to existing Cue service on port " + _activePort);
                if (_openBrowserWhenReady)
                {
                    _openBrowserWhenReady = false;
                    OpenBrowser();
                }
                return;
            }

            if (IsPortInUse(_activePort) && !CheckCueHealth(_activePort))
            {
                if (_portForced)
                {
                    string conflict = string.Format("Cue · 端口 {0} 已被占用", _activePort);
                    UpdateUiStatus(conflict, conflict);
                    WriteLog("Port conflict on forced port " + _activePort);
                    return;
                }
                int selected = -1;
                for (int p = _activePort + 1; p <= _activePort + 20; p++)
                {
                    if (CheckCueHealth(p))
                    {
                        _activePort = p;
                        _isReady = true;
                        string runningText = string.Format("Cue · 运行中 (127.0.0.1:{0})", _activePort);
                        UpdateUiStatus(runningText, runningText);
                        if (_openBrowserWhenReady)
                        {
                            _openBrowserWhenReady = false;
                            OpenBrowser();
                        }
                        return;
                    }
                    if (!IsPortInUse(p))
                    {
                        selected = p;
                        break;
                    }
                }
                if (selected < 0)
                {
                    string conflict = string.Format("Cue · 端口 {0} 已被占用", _activePort);
                    UpdateUiStatus(conflict, conflict);
                    return;
                }
                _activePort = selected;
            }

            string pythonExe = LocatePythonExecutable();
            if (string.IsNullOrEmpty(pythonExe))
            {
                UpdateUiStatus("Cue · 未找到运行环境", "Cue · 未找到运行环境");
                WriteLog("ERROR: Could not find runtime\\python.exe or system Python.");
                return;
            }

            try
            {
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = pythonExe;
                psi.Arguments = string.Format(
                    "-X utf8 -s -B -m cinebridge --data \"{0}\" serve --host 0.0.0.0 --port {1}",
                    _dataDir,
                    _activePort);
                psi.WorkingDirectory = _exeDir;
                psi.CreateNoWindow = true;
                psi.UseShellExecute = false;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;

                psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
                psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
                psi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
                psi.EnvironmentVariables["CINEBRIDGE_DATA"] = _dataDir;

                Process proc = new Process();
                proc.StartInfo = psi;
                proc.EnableRaisingEvents = true;
                proc.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data)) WriteLog(e.Data);
                };
                proc.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data)) WriteLog(e.Data);
                };
                proc.Exited += OnBackendProcessExited;

                lock (_procLock)
                {
                    if (_isExiting) return;
                    proc.Start();
                    if (_jobHandle != IntPtr.Zero)
                    {
                        bool assigned = NativeMethods.AssignProcessToJobObject(_jobHandle, proc.Handle);
                        WriteLog(string.Format("Spawned python PID={0} on port={1} (JobAssigned={2})",
                            proc.Id, _activePort, assigned));
                    }
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();
                    _backendProc = proc;
                }

                // Poll /healthz up to 12 seconds (48 * 250ms)
                for (int attempt = 0; attempt < 48; attempt++)
                {
                    if (_isExiting || _isRestarting) return;
                    if (proc.HasExited)
                    {
                        break;
                    }
                    if (CheckCueHealth(_activePort))
                    {
                        _isReady = true;
                        string runningText = string.Format("Cue · 运行中 (127.0.0.1:{0})", _activePort);
                        UpdateUiStatus(runningText, runningText);
                        WriteLog("Cue backend ready at http://127.0.0.1:" + _activePort);
                        if (_openBrowserWhenReady)
                        {
                            _openBrowserWhenReady = false;
                            OpenBrowser();
                        }
                        return;
                    }
                    Thread.Sleep(250);
                }

                if (!_isExiting && !_isRestarting && !_isReady)
                {
                    UpdateUiStatus("Cue · 启动超时 (点击重启)", "Cue · 启动超时");
                    WriteLog("ERROR: Health check timed out on port " + _activePort);
                }
            }
            catch (Exception ex)
            {
                UpdateUiStatus("Cue · 启动失败", "Cue · 启动失败");
                WriteLog("Backend launch exception: " + ex);
            }
        }

        private void OnBackendProcessExited(object sender, EventArgs e)
        {
            if (_isExiting || _isRestarting) return;
            _isReady = false;
            int code = -1;
            try
            {
                Process p = sender as Process;
                if (p != null) code = p.ExitCode;
            }
            catch
            {
            }
            WriteLog("Backend python exited with code " + code);
            UpdateUiStatus("Cue · 服务已停止", "Cue · 服务已停止");
        }

        private void StopBackendProcess()
        {
            Process proc = null;
            lock (_procLock)
            {
                proc = _backendProc;
                _backendProc = null;
            }
            _isReady = false;
            if (proc != null)
            {
                try
                {
                    if (!proc.HasExited)
                    {
                        proc.Kill();
                        proc.WaitForExit(2000);
                    }
                }
                catch
                {
                }
                finally
                {
                    try { proc.Dispose(); } catch { }
                }
            }
        }

        private void OpenBrowser()
        {
            string url = string.Format("http://127.0.0.1:{0}", _activePort);
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(url);
                psi.UseShellExecute = true;
                Process.Start(psi);
            }
            catch (Exception ex)
            {
                WriteLog("OpenBrowser failed: " + ex.Message);
            }
        }

        private bool IsAutoStartEnabled()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunRegistryKey, false))
                {
                    if (key == null) return false;
                    string val = key.GetValue(RunValueName) as string;
                    if (string.IsNullOrEmpty(val)) return false;
                    return val.IndexOf(_exePath, StringComparison.OrdinalIgnoreCase) >= 0;
                }
            }
            catch
            {
                return false;
            }
        }

        private void SetAutoStartEnabled(bool enable)
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunRegistryKey))
                {
                    if (key == null) return;
                    if (enable)
                    {
                        string cmd = string.Format("\"{0}\" --autostart", _exePath);
                        key.SetValue(RunValueName, cmd, RegistryValueKind.String);
                    }
                    else
                    {
                        key.DeleteValue(RunValueName, false);
                    }
                }
            }
            catch (Exception ex)
            {
                WriteLog("SetAutoStart failed: " + ex.Message);
            }
        }

        private void OnMenuOpening(object sender, CancelEventArgs e)
        {
            _autoStartItem.Checked = IsAutoStartEnabled();
        }

        private void OnTrayMouseClick(object sender, MouseEventArgs e)
        {
            if (e.Button == MouseButtons.Left)
            {
                HandleUserOpenRequest();
            }
        }

        private void OnTrayDoubleClick(object sender, EventArgs e)
        {
            HandleUserOpenRequest();
        }

        private void OnOpenMainUiClick(object sender, EventArgs e)
        {
            HandleUserOpenRequest();
        }

        private void HandleUserOpenRequest()
        {
            if (_isReady || CheckCueHealth(_activePort))
            {
                _isReady = true;
                OpenBrowser();
            }
            else
            {
                _openBrowserWhenReady = true;
                bool needsStart = false;
                lock (_procLock)
                {
                    needsStart = (_backendProc == null || _backendProc.HasExited);
                }
                if (needsStart && !_isRestarting)
                {
                    StartBackendAsync(false);
                }
            }
        }

        private void OnExternalReopenSignaled(object state, bool timedOut)
        {
            if (_isExiting) return;
            _uiContext.Post(delegate(object s)
            {
                HandleUserOpenRequest();
            }, null);
        }

        private void OnToggleAutoStartClick(object sender, EventArgs e)
        {
            bool next = !IsAutoStartEnabled();
            SetAutoStartEnabled(next);
            _autoStartItem.Checked = IsAutoStartEnabled();
        }

        private void OnOpenDataDirClick(object sender, EventArgs e)
        {
            try
            {
                string target = _dataDir;
                if (!Directory.Exists(target))
                {
                    Directory.CreateDirectory(target);
                }
                ProcessStartInfo psi = new ProcessStartInfo("explorer.exe", "\"" + target + "\"");
                psi.UseShellExecute = true;
                Process.Start(psi);
            }
            catch (Exception ex)
            {
                WriteLog("OpenDataDir failed: " + ex.Message);
            }
        }

        private void OnRestartBackendClick(object sender, EventArgs e)
        {
            if (_isRestarting || _isExiting) return;
            StartBackendAsync(true);
        }

        private void OnExitClick(object sender, EventArgs e)
        {
            ShutdownAndExit();
        }

        private void OnApplicationExit(object sender, EventArgs e)
        {
            CleanupResources();
        }

        private void ShutdownAndExit()
        {
            if (_isExiting) return;
            _isExiting = true;
            CleanupResources();
            Application.Exit();
        }

        private void CleanupResources()
        {
            _isExiting = true;
            try
            {
                if (_reopenWaitRegistration != null)
                {
                    _reopenWaitRegistration.Unregister(null);
                    _reopenWaitRegistration = null;
                }
            }
            catch
            {
            }

            try
            {
                _notifyIcon.Visible = false;
                _notifyIcon.Dispose();
            }
            catch
            {
            }

            StopBackendProcess();

            if (_jobHandle != IntPtr.Zero)
            {
                NativeMethods.CloseHandle(_jobHandle);
                _jobHandle = IntPtr.Zero;
            }
        }
    }

    internal static class Program
    {
        private static int ParseTargetPort(string[] args, out bool forced)
        {
            forced = false;
            for (int i = 0; i < args.Length - 1; i++)
            {
                if (string.Equals(args[i], "--port", StringComparison.OrdinalIgnoreCase))
                {
                    int p;
                    if (int.TryParse(args[i + 1], out p) && p >= 1 && p <= 65535)
                    {
                        forced = true;
                        return p;
                    }
                }
            }

            string raw = Environment.GetEnvironmentVariable("CUE_PORT");
            if (string.IsNullOrWhiteSpace(raw))
            {
                raw = Environment.GetEnvironmentVariable("CINEBRIDGE_PORT");
            }
            if (!string.IsNullOrWhiteSpace(raw))
            {
                int envPort;
                if (int.TryParse(raw.Trim(), out envPort) && envPort >= 1 && envPort <= 65535)
                {
                    forced = true;
                    return envPort;
                }
            }
            return 8766;
        }

        private static bool IsSilentStartup(string[] args)
        {
            for (int i = 0; i < args.Length; i++)
            {
                if (string.Equals(args[i], "--autostart", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(args[i], "--silent", StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
            return string.Equals(Environment.GetEnvironmentVariable("CUE_SILENT"), "1", StringComparison.Ordinal);
        }

        [STAThread]
        private static int Main(string[] args)
        {
            try { NativeMethods.SetProcessDPIAware(); } catch { }
            ServicePointManager.Expect100Continue = false;

            bool portForced;
            int port = ParseTargetPort(args, out portForced);
            bool silent = IsSilentStartup(args);

            string mutexName = (port == 8766)
                ? @"Local\MukiCueTrayMutex"
                : (@"Local\MukiCueTrayMutex_" + port);
            string eventName = (port == 8766)
                ? @"Local\MukiCueTrayOpenEvent"
                : (@"Local\MukiCueTrayOpenEvent_" + port);

            bool createdNew = false;
            Mutex instanceMutex = null;
            EventWaitHandle reopenEvent = null;

            try
            {
                instanceMutex = new Mutex(true, mutexName, out createdNew);
                if (!createdNew)
                {
                    if (!silent)
                    {
                        bool signaled = false;
                        try
                        {
                            using (EventWaitHandle existing = EventWaitHandle.OpenExisting(eventName))
                            {
                                signaled = existing.Set();
                            }
                        }
                        catch
                        {
                        }

                        if (!signaled)
                        {
                            try
                            {
                                ProcessStartInfo psi = new ProcessStartInfo(
                                    string.Format("http://127.0.0.1:{0}", port));
                                psi.UseShellExecute = true;
                                Process.Start(psi);
                            }
                            catch
                            {
                            }
                        }
                    }
                    return 0;
                }

                reopenEvent = new EventWaitHandle(false, EventResetMode.AutoReset, eventName);

                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new CueApplicationContext(port, portForced, silent, reopenEvent));
                return 0;
            }
            finally
            {
                if (reopenEvent != null)
                {
                    try { reopenEvent.Close(); } catch { }
                }
                if (instanceMutex != null)
                {
                    if (createdNew)
                    {
                        try { instanceMutex.ReleaseMutex(); } catch { }
                    }
                    try { instanceMutex.Close(); } catch { }
                }
            }
        }
    }
}

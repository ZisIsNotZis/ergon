using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Threading;
using System.Windows.Forms;

internal static class Desktop
{
    private static readonly string Data = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".ergon");

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            Application.EnableVisualStyles();
#if INSTALLER
            string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "Programs", "Ergon");
            var assembly = Assembly.GetExecutingAssembly();
            string version = assembly.ManifestModule.ModuleVersionId.ToString("N");
            string destination = Path.Combine(root, version);
            Directory.CreateDirectory(root);
            if (!Directory.Exists(destination))
            {
                string staging = Path.Combine(root, ".install-" + Guid.NewGuid().ToString("N"));
                Directory.CreateDirectory(staging);
                try
                {
                    using (var payload = assembly.GetManifestResourceStream("ErgonPayload"))
                    using (var archive = new ZipArchive(payload, ZipArchiveMode.Read))
                        archive.ExtractToDirectory(staging);
                    Directory.Move(staging, destination);
                }
                finally
                {
                    if (Directory.Exists(staging)) Directory.Delete(staging, true);
                }
            }
            string launcher = Path.Combine(destination, "Ergon.exe");
            Shortcut(launcher);
            if (Array.IndexOf(args, "--install-only") < 0) Process.Start(launcher);
            return 0;
#else
            if (Array.IndexOf(args, "--configure") >= 0) { Configure(); return 0; }
            using (var mutex = new Mutex(false, @"Local\Ergon.Desktop"))
            {
                bool locked;
                try { locked = mutex.WaitOne(0); }
                catch (AbandonedMutexException) { locked = true; }
                if (!locked)
                {
                    string urlFile = Path.Combine(Data, "windows-url");
                    Uri url;
                    if (File.Exists(urlFile) && Uri.TryCreate(File.ReadAllText(urlFile), UriKind.Absolute, out url)
                        && url.Scheme == "http" && url.Host == "127.0.0.1")
                        Process.Start(new ProcessStartInfo(url.AbsoluteUri) { UseShellExecute = true });
                    return 0;
                }
                try
                {
                    using (var session = new ErgonSession()) Application.Run(session);
                    return 0;
                }
                finally { mutex.ReleaseMutex(); }
            }
#endif
        }
        catch (Exception error)
        {
            if (Array.IndexOf(args, "--install-only") < 0)
                MessageBox.Show(error.Message, "Ergon", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static void Shortcut(string launcher)
    {
        var shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
        Directory.CreateDirectory(programs);
        object link = shell.GetType().InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell,
            new object[] { Path.Combine(programs, "Ergon.lnk") });
        link.GetType().InvokeMember("TargetPath", BindingFlags.SetProperty, null, link, new object[] { launcher });
        link.GetType().InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, link,
            new object[] { Path.GetDirectoryName(launcher) });
        link.GetType().InvokeMember("Save", BindingFlags.InvokeMethod, null, link, null);
    }

    private static void Configure()
    {
        using (var window = new Form { Text = "Configure DeepSeek", Width = 430, Height = 155,
            StartPosition = FormStartPosition.CenterScreen, FormBorderStyle = FormBorderStyle.FixedDialog,
            MinimizeBox = false, MaximizeBox = false })
        {
            var input = new TextBox { Left = 15, Top = 37, Width = 382, UseSystemPasswordChar = true };
            var label = new Label { Text = "DeepSeek API key", Left = 15, Top = 13, Width = 382 };
            var save = new Button { Text = "Save", Left = 315, Top = 69, Width = 82 };
            save.Click += delegate
            {
                string key = input.Text.Trim();
                if (key.Length == 0 || System.Text.RegularExpressions.Regex.IsMatch(key, @"\s"))
                {
                    MessageBox.Show(window, "Paste a valid DeepSeek API key.", "Ergon");
                    return;
                }
                Directory.CreateDirectory(Data);
                string target = Path.Combine(Data, "deepseek.key");
                string staging = Path.Combine(Data, ".key-" + Guid.NewGuid().ToString("N"));
                var policy = new FileSecurity();
                policy.SetAccessRuleProtection(true, false);
                policy.AddAccessRule(new FileSystemAccessRule(WindowsIdentity.GetCurrent().User,
                    FileSystemRights.FullControl, AccessControlType.Allow));
                try
                {
                    using (var file = new FileStream(staging, FileMode.CreateNew, FileSystemRights.WriteData,
                        FileShare.None, 4096, FileOptions.None, policy))
                    using (var writer = new StreamWriter(file)) writer.WriteLine(key);
                    if (File.Exists(target)) File.Replace(staging, target, null);
                    else File.Move(staging, target);
                    window.Close();
                }
                finally { if (File.Exists(staging)) File.Delete(staging); }
            };
            window.Controls.AddRange(new Control[] { label, input, save });
            window.AcceptButton = save;
            window.ShowDialog();
        }
    }

    private sealed class ErgonSession : ApplicationContext
    {
        private readonly Process service;
        private readonly NotifyIcon icon;
        private readonly Control dispatcher = new Control();
        private readonly string addressFile = Path.Combine(Data, "windows-url");
        private string address;
        private bool stopping;

        public ErgonSession()
        {
            string root = AppDomain.CurrentDomain.BaseDirectory;
            Directory.CreateDirectory(Data);
            var menu = new ContextMenuStrip();
            menu.Items.Add("Open Ergon", null, delegate { Open(); });
            menu.Items.Add("Configure DeepSeek", null, delegate { Configure(); });
            menu.Items.Add("Quit", null, delegate { ExitThread(); });
            icon = new NotifyIcon { Icon = System.Drawing.SystemIcons.Application, Text = "Ergon",
                ContextMenuStrip = menu, Visible = true };
            icon.DoubleClick += delegate { Open(); };
            File.Delete(addressFile);
            string demoMarker = Path.Combine(Data, ".windows-demo-installed");
            string demo = File.Exists(demoMarker) ? "" : " --demo";
            var options = new ProcessStartInfo(Path.Combine(root, "python", "python.exe"),
                "-X utf8 -m ergon serve --port 0" + demo)
            {
                WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            service = new Process { StartInfo = options, EnableRaisingEvents = true };
            var handle = dispatcher.Handle;
            string log = Path.Combine(Data, "windows.log");
            service.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
            {
                if (e.Data != null && e.Data.StartsWith("Ergon http://127.0.0.1:", StringComparison.Ordinal))
                    dispatcher.BeginInvoke(new Action(delegate
                    {
                        address = e.Data.Substring(6);
                        File.WriteAllText(addressFile, address);
                        File.WriteAllText(demoMarker, "");
                        Open();
                    }));
            };
            service.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
            {
                if (e.Data != null) File.AppendAllText(log, e.Data + Environment.NewLine);
            };
            service.Exited += delegate
            {
                if (!stopping)
                    dispatcher.BeginInvoke(new Action(delegate
                    {
                        MessageBox.Show("Ergon stopped. Details are in " + log, "Ergon");
                        ExitThread();
                    }));
            };
            service.Start();
            service.BeginOutputReadLine();
            service.BeginErrorReadLine();
        }

        private void Open()
        {
            if (address != null) Process.Start(new ProcessStartInfo(address) { UseShellExecute = true });
        }

        protected override void ExitThreadCore()
        {
            stopping = true;
            File.Delete(addressFile);
            if (!service.HasExited) { service.Kill(); service.WaitForExit(); }
            service.Dispose();
            icon.Dispose();
            dispatcher.Dispose();
            base.ExitThreadCore();
        }
    }
}

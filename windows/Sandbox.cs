using System;
using System.ComponentModel;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;

internal static class Sandbox
{
    [StructLayout(LayoutKind.Sequential)]
    private struct SecurityCapabilities
    {
        public IntPtr Sid, Capabilities;
        public uint Count, Reserved;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfo
    {
        public int Size;
        public IntPtr Reserved, Desktop, Title;
        public uint X, Y, XSize, YSize, XCount, YCount, Fill, Flags;
        public ushort Show, ReservedSize;
        public IntPtr Reserved2, Input, Output, Error;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfoEx
    {
        public StartupInfo Startup;
        public IntPtr Attributes;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        public IntPtr Process, Thread;
        public uint ProcessId, ThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JobLimits
    {
        public long ProcessTime, JobTime;
        public uint Flags;
        public UIntPtr MinWorkingSet, MaxWorkingSet;
        public uint Processes;
        public UIntPtr Affinity;
        public uint Priority, Scheduling;
        public ulong Reads, Writes, Others, ReadBytes, WriteBytes, OtherBytes;
        public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
    }

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    private static extern int CreateAppContainerProfile(string name, string display, string description,
        IntPtr capabilities, uint count, out IntPtr sid);
    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    private static extern int DeleteAppContainerProfile(string name);
    [DllImport("advapi32.dll")]
    private static extern IntPtr FreeSid(IntPtr sid);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool InitializeProcThreadAttributeList(IntPtr attributes, int count, int flags, ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool UpdateProcThreadAttribute(IntPtr attributes, uint flags, IntPtr attribute,
        IntPtr value, IntPtr size, IntPtr previous, IntPtr returned);
    [DllImport("kernel32.dll")]
    private static extern void DeleteProcThreadAttributeList(IntPtr attributes);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CreateProcess(string application, StringBuilder command, IntPtr processAttributes,
        IntPtr threadAttributes, bool inherit, uint flags, IntPtr environment, string cwd,
        ref StartupInfoEx startup, out ProcessInfo process);
    [DllImport("kernel32.dll")]
    private static extern IntPtr GetStdHandle(int handle);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr CreateJobObject(IntPtr attributes, IntPtr name);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(IntPtr job, int info, ref JobLimits limits, uint size);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetExitCodeProcess(IntPtr process, out uint code);
    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll")]
    private static extern bool TerminateProcess(IntPtr handle, uint code);

    private static void Require(bool ok, string action)
    {
        if (!ok) throw new Win32Exception(Marshal.GetLastWin32Error(), action + " (Win32 " + Marshal.GetLastWin32Error() + ")");
    }

    private static string Quote(string argument)
    {
        var result = new StringBuilder("\"");
        int backslashes = 0;
        foreach (char character in argument)
        {
            if (character == '\\') { backslashes++; continue; }
            result.Append('\\', character == '"' ? 2 * backslashes + 1 : backslashes);
            result.Append(character);
            backslashes = 0;
        }
        return result.Append('\\', backslashes * 2).Append('"').ToString();
    }

    private static void Grant(string directory, SecurityIdentifier sid, bool writable, bool remove = false)
    {
        var acl = Directory.GetAccessControl(directory, AccessControlSections.Access);
        var rights = writable ? FileSystemRights.Modify : FileSystemRights.ReadAndExecute;
        var rule = new FileSystemAccessRule(sid, rights, InheritanceFlags.ContainerInherit |
            InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow);
        if (remove) acl.RemoveAccessRuleSpecific(rule);
        else acl.AddAccessRule(rule);
        Directory.SetAccessControl(directory, acl);
        if (writable && !remove)
        {
            var command = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "icacls.exe"),
                Quote(directory) + " /setintegritylevel (OI)(CI)L /T /Q");
            command.UseShellExecute = false;
            command.CreateNoWindow = true;
            command.RedirectStandardOutput = true;
            using (var process = Process.Start(command))
            {
                string output = process.StandardOutput.ReadToEnd();
                process.WaitForExit();
                if (process.ExitCode != 0)
                    throw new InvalidOperationException("Set workspace integrity level: " + output);
            }
        }
    }

    public static int Main(string[] args)
    {
        try
        {
            using (var mutex = new Mutex(false, @"Local\Ergon.Workspace"))
            {
                try { mutex.WaitOne(); }
                catch (AbandonedMutexException) { }
                try { return Execute(args); }
                finally { mutex.ReleaseMutex(); }
            }
        }
        catch (Exception error) { Console.Error.WriteLine("Ergon sandbox: " + error); return 125; }
    }

    private static int Execute(string[] args)
    {
        int separator = Array.IndexOf(args, "--");
        if (separator < 4 || args.Length <= separator + 1)
            throw new ArgumentException("Expected timeout, working directory, read root, write root and command.");

        IntPtr sid;
        string profile = "Ergon.Workspace." + Guid.NewGuid().ToString("N");
        int status = CreateAppContainerProfile(profile, "Ergon Workspace", "Isolated workspace execution",
            IntPtr.Zero, 0, out sid);
        Marshal.ThrowExceptionForHR(status);
        try
        {
            var identity = new SecurityIdentifier(sid);
            int granted = 2;
            try
            {
                for (; granted < separator; granted++)
                    Grant(args[granted].Substring(1), identity, args[granted][0] == '+');
                return Run(args, separator, sid);
            }
            finally
            {
                for (int i = granted - 1; i >= 2; i--)
                    Grant(args[i].Substring(1), identity, args[i][0] == '+', remove: true);
            }
        }
        finally { FreeSid(sid); DeleteAppContainerProfile(profile); }
    }

    private static int Run(string[] args, int separator, IntPtr sid)
    {
        IntPtr size = IntPtr.Zero;
        InitializeProcThreadAttributeList(IntPtr.Zero, 2, 0, ref size);
        IntPtr attributes = Marshal.AllocHGlobal(size);
        IntPtr capabilities = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(SecurityCapabilities)));
        IntPtr handles = Marshal.AllocHGlobal(IntPtr.Size * 3);
        IntPtr job = IntPtr.Zero;
        IntPtr environment = IntPtr.Zero;
        bool initialized = false;
        ProcessInfo process = new ProcessInfo();
        try
        {
            Require(InitializeProcThreadAttributeList(attributes, 2, 0, ref size), "Initialize process attributes");
            initialized = true;
            Marshal.StructureToPtr(new SecurityCapabilities { Sid = sid }, capabilities, false);
            Require(UpdateProcThreadAttribute(attributes, 0, new IntPtr(0x20009), capabilities,
                new IntPtr(Marshal.SizeOf(typeof(SecurityCapabilities))), IntPtr.Zero, IntPtr.Zero), "Set AppContainer");
            var startup = new StartupInfoEx { Attributes = attributes };
            startup.Startup.Size = Marshal.SizeOf(typeof(StartupInfoEx));
            startup.Startup.Flags = 0x100;
            startup.Startup.Input = GetStdHandle(-10);
            startup.Startup.Output = GetStdHandle(-11);
            startup.Startup.Error = GetStdHandle(-12);
            Marshal.WriteIntPtr(handles, 0, startup.Startup.Input);
            Marshal.WriteIntPtr(handles, IntPtr.Size, startup.Startup.Output);
            Marshal.WriteIntPtr(handles, IntPtr.Size * 2, startup.Startup.Error);
            Require(UpdateProcThreadAttribute(attributes, 0, new IntPtr(0x20002), handles,
                new IntPtr(IntPtr.Size * 3), IntPtr.Zero, IntPtr.Zero), "Allow only standard stream handles");
            job = CreateJobObject(IntPtr.Zero, IntPtr.Zero);
            Require(job != IntPtr.Zero, "Create job object");
            var limits = new JobLimits { Flags = 0x2000 | 0x200 | 8, Processes = 16,
                JobMemory = new UIntPtr(3UL * 1024 * 1024 * 1024) };
            Require(SetInformationJobObject(job, 9, ref limits, (uint)Marshal.SizeOf(typeof(JobLimits))), "Set job limits");
            var command = new StringBuilder();
            for (int i = separator + 1; i < args.Length; i++)
            {
                if (command.Length > 0) command.Append(' ');
                command.Append(Quote(args[i]));
            }
            var variables = new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (DictionaryEntry item in Environment.GetEnvironmentVariables())
                variables[(string)item.Key] = (string)item.Value;
            foreach (string name in new[] { "LOCALAPPDATA", "APPDATA", "USERPROFILE" })
                variables[name] = variables["TEMP"];
            var block = new StringBuilder();
            foreach (var item in variables) block.Append(item.Key).Append('=').Append(item.Value).Append('\0');
            block.Append('\0');
            environment = Marshal.StringToHGlobalUni(block.ToString());
            Require(CreateProcess(args[separator + 1], command, IntPtr.Zero, IntPtr.Zero, true,
                0x80000 | 0x08000000 | 0x400 | 4, environment, args[1], ref startup, out process), "Start isolated process");
            if (!AssignProcessToJobObject(job, process.Process))
            {
                int failure = Marshal.GetLastWin32Error();
                TerminateProcess(process.Process, 125);
                throw new Win32Exception(failure, "Attach process to job object");
            }
            Require(ResumeThread(process.Thread) != uint.MaxValue, "Resume isolated process");
            uint wait = WaitForSingleObject(process.Process, uint.Parse(args[0]) * 1000);
            if (wait == 258) return 124;
            Require(wait == 0, "Wait for isolated process");
            uint code;
            Require(GetExitCodeProcess(process.Process, out code), "Read isolated process exit code");
            return unchecked((int)code);
        }
        finally
        {
            if (job != IntPtr.Zero) CloseHandle(job);
            if (process.Thread != IntPtr.Zero) CloseHandle(process.Thread);
            if (process.Process != IntPtr.Zero) CloseHandle(process.Process);
            if (initialized) DeleteProcThreadAttributeList(attributes);
            if (environment != IntPtr.Zero) Marshal.FreeHGlobal(environment);
            Marshal.FreeHGlobal(handles);
            Marshal.FreeHGlobal(capabilities);
            Marshal.FreeHGlobal(attributes);
        }
    }
}

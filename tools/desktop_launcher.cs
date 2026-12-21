using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;

[assembly: AssemblyTitle("YTavern")]
[assembly: AssemblyProduct("YTavern")]
[assembly: AssemblyDescription("YTavern 桌面启动器")]

internal static class DesktopLauncher
{
    private const string Caption = "YTavern";

    [STAThread]
    private static int Main()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            // Keep Python selection, single-instance handling and browser fallback in start.bat.
            var start = new ProcessStartInfo(Path.Combine(root, "start.bat")) {
                WorkingDirectory = root,
                UseShellExecute = true,
                WindowStyle = ProcessWindowStyle.Hidden
            };
            using (Process launcher = Process.Start(start))
            {
                launcher.WaitForExit();
                if (launcher.ExitCode == 0) return 0;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, Caption, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        MessageBox.Show("酒馆没有启动。双击同一目录的 start.bat 可以查看具体原因。",
                        Caption, MessageBoxButtons.OK, MessageBoxIcon.Information);
        return 1;
    }
}

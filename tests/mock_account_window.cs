using System;
using System.Drawing;
using System.IO;
using System.Text;
using System.Windows.Forms;

internal sealed class MockAccountWindow : Form
{
    private readonly string statePath;
    private readonly string commandPath;
    private readonly Button avatar;
    private readonly Button avatarDup;
    private readonly Timer poll;
    private Form overlay;
    private ContextMenuStrip menu;
    private string account = "A";
    private string lang = "zh";
    private string place = "top-right";
    private bool duplicate;

    public MockAccountWindow(string statePath, string commandPath)
    {
        this.statePath = statePath;
        this.commandPath = commandPath;
        Text = "GeminiDock-Mock-Account";
        AccessibleName = "GeminiDock-Mock-Account";
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.Manual;
        Location = new Point(20, 20);
        ClientSize = new Size(480, 400);
        TopMost = true;
        ShowInTaskbar = true;

        avatar = MakeAvatar("avatar");
        avatarDup = MakeAvatar("avatar-dup");
        avatarDup.Visible = false;
        Controls.Add(avatar);
        Controls.Add(avatarDup);

        poll = new Timer();
        poll.Interval = 80;
        poll.Tick += OnTick;
        Shown += OnShown;
        FormClosed += OnClosed;
    }

    private static Button MakeAvatar(string automationId)
    {
        var button = new Button();
        button.Name = automationId;
        button.AccessibleName = "";
        button.AccessibleRole = AccessibleRole.PushButton;
        button.Size = new Size(56, 56);
        button.FlatStyle = FlatStyle.Flat;
        button.TabStop = true;
        button.Text = "";
        return button;
    }

    private void OnShown(object sender, EventArgs e)
    {
        ApplyLayout();
        poll.Start();
        WriteState();
    }

    private void OnClosed(object sender, FormClosedEventArgs e)
    {
        poll.Stop();
        HideOverlay();
        HideMenu();
    }

    private void OnTick(object sender, EventArgs e)
    {
        if (!File.Exists(commandPath))
            return;
        string raw;
        try
        {
            raw = File.ReadAllText(commandPath, Encoding.UTF8).Trim();
        }
        catch (IOException)
        {
            return;
        }
        if (raw.Length == 0)
            return;
        if (raw == "quit")
        {
            Close();
            return;
        }
        if (raw.StartsWith("account:"))
            account = raw.Substring(8);
        else if (raw.StartsWith("lang:"))
            lang = raw.Substring(5);
        else if (raw.StartsWith("place:"))
            place = raw.Substring(6);
        else if (raw.StartsWith("origin:"))
        {
            string[] parts = raw.Substring(7).Split(',');
            if (parts.Length == 2)
                Location = new Point(int.Parse(parts[0]), int.Parse(parts[1]));
        }
        else if (raw == "duplicate:on")
            duplicate = true;
        else if (raw == "duplicate:off")
            duplicate = false;
        else if (raw == "overlay:on")
            ShowOverlay();
        else if (raw == "overlay:off")
            HideOverlay();
        else if (raw == "menu:on")
            ShowMenu();
        else if (raw == "menu:off")
            HideMenu();
        ApplyLayout();
        WriteState();
        // Acknowledge only once readers can see the complete new state.
        File.Delete(commandPath);
    }

    private string LabelFor(string id)
    {
        string mail = id == "B" ? "beta@example.invalid" : "alpha@example.invalid";
        if (lang == "en")
            return "Google Account (" + mail + ")";
        return "Google \u8d26\u53f7 (" + mail + ")";
    }

    private void ApplyLayout()
    {
        avatar.AccessibleName = LabelFor(account);
        avatarDup.AccessibleName = LabelFor(account);
        Place(avatar, place);
        if (duplicate)
        {
            avatarDup.Visible = true;
            Place(avatarDup, place == "top-right" ? "top-left" : "top-right");
        }
        else
        {
            avatarDup.Visible = false;
        }
        if (overlay != null && overlay.Visible)
            Cover(overlay);
        if (menu != null && menu.Visible)
            menu.Show(avatar, new Point(0, avatar.Height));
    }

    private void Place(Button button, string corner)
    {
        int pad = 16;
        int x = pad;
        int y = pad;
        if (corner == "top-right")
            x = ClientSize.Width - button.Width - pad;
        else if (corner == "bottom-left")
            y = ClientSize.Height - button.Height - pad;
        button.Location = new Point(x, y);
    }

    private Rectangle AvatarScreen()
    {
        return avatar.RectangleToScreen(avatar.ClientRectangle);
    }

    private void Cover(Form form)
    {
        Rectangle r = AvatarScreen();
        form.Bounds = new Rectangle(r.X - 8, r.Y - 8, r.Width + 16, r.Height + 16);
        form.TopMost = true;
        form.Visible = true;
    }

    private void ShowOverlay()
    {
        if (overlay == null)
        {
            overlay = new Form();
            overlay.FormBorderStyle = FormBorderStyle.None;
            overlay.ShowInTaskbar = false;
            overlay.StartPosition = FormStartPosition.Manual;
            overlay.BackColor = Color.Orange;
            overlay.Text = "GeminiDock-Mock-Overlay";
            overlay.AccessibleName = "GeminiDock-Mock-Overlay";
            overlay.TopMost = true;
        }
        Cover(overlay);
        overlay.Show();
    }

    private void HideOverlay()
    {
        if (overlay != null)
        {
            overlay.Hide();
        }
    }

    private void ShowMenu()
    {
        if (menu == null)
        {
            menu = new ContextMenuStrip();
            menu.Items.Add("Switch synthetic account");
            menu.Items.Add("Manage synthetic account");
        }
        ShowOverlay();
        menu.Show(avatar, new Point(0, avatar.Height));
    }

    private void HideMenu()
    {
        if (menu != null)
            menu.Hide();
        HideOverlay();
    }

    private void WriteState()
    {
        long hwnd = Handle.ToInt64();
        string json = "{\"hwnd\":" + hwnd +
                      ",\"pid\":" + System.Diagnostics.Process.GetCurrentProcess().Id +
                      ",\"account\":\"" + account +
                      "\",\"lang\":\"" + lang +
                      "\",\"place\":\"" + place +
                      "\",\"duplicate\":" + (duplicate ? "true" : "false") +
                      ",\"overlay\":" + ((overlay != null && overlay.Visible) ? "true" : "false") +
                      ",\"menu\":" + ((menu != null && menu.Visible) ? "true" : "false") +
                      "}";
        string tmp = statePath + ".tmp";
        File.WriteAllText(tmp, json, new UTF8Encoding(false));
        if (File.Exists(statePath))
            File.Replace(tmp, statePath, null);
        else
            File.Move(tmp, statePath);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 2)
            return 2;
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new MockAccountWindow(args[0], args[1]));
        return 0;
    }
}

// PaintWatch Disk Check. .NET Framework 4.x console application.
// Build in a Developer Command Prompt:
// csc /nologo /optimize+ /platform:anycpu /out:DiskCheck.exe DiskCheck.cs
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

class DiskCheck
{
    static readonly StringBuilder report = new StringBuilder();
    static int skipped;
    static readonly HashSet<string> caches = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
        "GrShaderCache", "ShaderCache", "GraphiteDawnCache", "Media Cache"
    };

    static void Line(string text)
    {
        report.Append(text).Append("\r\n");
        Console.WriteLine(text);
    }

    static string Size(long bytes)
    {
        if (bytes < 0) return "нет данных";
        if (bytes > 0 && bytes < 1048576) return "<1 МБ";
        return bytes >= 1073741824 ?
            (bytes / 1073741824.0).ToString("0.00", CultureInfo.InvariantCulture).Replace('.', ',') + " ГБ" :
            (bytes / 1048576.0).ToString("0", CultureInfo.InvariantCulture) + " МБ";
    }

    static void Row(string label, long bytes)
    {
        Line(label.PadRight(41) + Size(bytes).PadLeft(14));
    }

    static string Env(string key)
    {
        return Environment.GetEnvironmentVariable(key) ?? "";
    }

    static string Join(string root, string name)
    {
        return String.IsNullOrWhiteSpace(root) ? "" : Path.Combine(root, name);
    }

    // Only inspect local absolute paths. Never descend into junctions or symlinks.
    static bool Local(string path)
    {
        if (String.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path) ||
            path.StartsWith(@"\\") || path.StartsWith("//")) return false;
        string root = Path.GetPathRoot(path);
        if (Path.DirectorySeparatorChar == '\\' && root.Length != 3) return false;
        if (new DriveInfo(root).DriveType == DriveType.Network) return false;
        DirectoryInfo parent = new DirectoryInfo(Path.GetFullPath(path)).Parent;
        for (; parent != null; parent = parent.Parent)
            if (parent.Exists && (parent.Attributes & FileAttributes.ReparsePoint) != 0) return false;
        return true;
    }

    static void FileSize(string label, string path, bool required = false)
    {
        long size = -1;
        try {
            if (Local(path)) {
                FileInfo f = new FileInfo(path);
                if (f.Exists && (f.Attributes & FileAttributes.ReparsePoint) == 0) size = f.Length;
            }
        } catch (Exception) { skipped++; }
        if (size >= 0 || required) Row(label, size);
    }

    sealed class Totals
    {
        public long Bytes, Cache, Archives;
        public int Copies;
        public long OldestSize, NewestSize;
        public DateTime Oldest = DateTime.MaxValue, Newest = DateTime.MinValue;

        public void AddCopy(string name, long size)
        {
            DateTime date;
            if (!DateTime.TryParseExact(name, "'prices-'yyyyMMdd-HHmmss-ffffff'.sqlite3'",
                    CultureInfo.InvariantCulture, DateTimeStyles.None, out date)) return;
            Copies++;
            if (date < Oldest) { Oldest = date; OldestSize = size; }
            if (date > Newest) { Newest = date; NewestSize = size; }
        }
    }

    static void Scan(DirectoryInfo dir, Totals totals, bool inCache, bool backups)
    {
        FileSystemInfo[] items;
        try {
            if ((dir.Attributes & FileAttributes.ReparsePoint) != 0) { skipped++; return; }
            items = dir.GetFileSystemInfos();
        } catch (Exception) { skipped++; return; }

        foreach (FileSystemInfo item in items) {
            try {
                if ((item.Attributes & FileAttributes.ReparsePoint) != 0) { skipped++; continue; }
                DirectoryInfo child = item as DirectoryInfo;
                if (child != null) {
                    Scan(child, totals, inCache || caches.Contains(child.Name), false);
                    continue;
                }
                long bytes = ((FileInfo)item).Length;
                totals.Bytes += bytes;
                if (inCache) totals.Cache += bytes;
                if (item.Name.StartsWith("PaintWatch", StringComparison.OrdinalIgnoreCase) &&
                    item.Name.EndsWith(".zip", StringComparison.OrdinalIgnoreCase)) totals.Archives += bytes;
                if (backups) totals.AddCopy(item.Name, bytes);
            } catch (Exception) { skipped++; }
        }
    }

    static Totals Folder(string label, string path, bool required = false, bool backups = false)
    {
        try {
            if (Local(path) && Directory.Exists(path)) {
                DirectoryInfo dir = new DirectoryInfo(path);
                if (dir.Parent != null && (dir.Attributes & FileAttributes.ReparsePoint) == 0) {
                    Totals totals = new Totals();
                    Scan(dir, totals, false, backups);
                    Row(label, totals.Bytes);
                    return totals;
                }
                skipped++;
            }
        } catch (Exception) { skipped++; }
        if (required) Row(label, -1);
        return null;
    }

    static void Collect()
    {
        string windows = Env("windir");
        string drive = Path.GetPathRoot(windows);
        string local = Env("LOCALAPPDATA");
        string pw = Env("PAINTWATCH_DATA_DIR");
        if (String.IsNullOrWhiteSpace(pw)) pw = Join(local, "PaintWatch");
        Line("Место на диске  ·  " + DateTime.Now.ToString("dd.MM.yyyy HH:mm"));
        try {
            DriveInfo disk = new DriveInfo(drive);
            Line("Системный диск   свободно " + Size(disk.AvailableFreeSpace) + " из " + Size(disk.TotalSize));
        } catch (Exception) { Line("Свободное место неизвестно"); }
        Line("Вложенные строки входят в размер папки.\r\n");
        Folder("PaintWatch", pw, true);
        FileSize("  База prices.sqlite3", Join(pw, "prices.sqlite3"), true);
        FileSize("  Журнал SQLite WAL", Join(pw, "prices.sqlite3-wal"));
        Totals copies = Folder("  Папка backups", Join(pw, "backups"), true, true);
        if (copies != null) {
            Line("  Копий базы по шаблону имени — " + copies.Copies);
            if (copies.Copies > 1) {
                Row("  Первая копия, " + copies.Oldest.ToString("dd.MM"), copies.OldestSize);
                Row("  Последняя копия, " + copies.Newest.ToString("dd.MM"), copies.NewestSize);
            }
        }
        Folder("  Старые профили браузера", Join(pw, "profiles"));
        Line("");
        Console.WriteLine("Считаю размеры папок Chrome и Windows…");
        Totals chrome = Folder("Chrome, все стандартные профили", Join(local, "Google/Chrome/User Data"), true);
        if (chrome != null) Row("  В том числе обычный кэш", chrome.Cache);
        Folder("Данные Chromium и Playwright", Join(local, "ms-playwright"));
        Folder("Данные Microsoft Edge", Join(local, "Microsoft/Edge/User Data"));
        Folder("Данные Telegram Desktop", Join(Env("APPDATA"), "Telegram Desktop"));
        Folder("Временные файлы пользователя", Env("TEMP"));
        Totals downloads = Folder("Загрузки", Join(Env("USERPROFILE"), "Downloads"));
        if (downloads != null && downloads.Archives > 0) Row("  Архивы PaintWatch", downloads.Archives);
        Folder("Рабочий стол", Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory));
        Folder("Программы в Apps", Join(drive, "Apps"));
        Folder("Временные файлы Windows", Join(windows, "Temp"));
        Folder("Загруженные обновления Windows", Join(windows, "SoftwareDistribution/Download"));
        foreach (string name in new[] { "pagefile.sys", "hiberfil.sys", "swapfile.sys", "Windows/MEMORY.DMP" })
            FileSize(name, Join(drive, name));
        Line("\r\nПропущено ссылок и недоступных объектов — " + skipped);
        Line("Оценка по размерам файлов в выбранных папках. Данные не удалялись.");
    }

    static int Main()
    {
        try { Console.OutputEncoding = new UTF8Encoding(false); } catch (Exception) {}
        int code = 0;
        try {
            Collect();
            string name = "Disk-" + DateTime.Now.ToString("yyyyMMdd-HHmmss-fff") + ".txt";
            string path = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, name);
            using (FileStream output = new FileStream(path, FileMode.CreateNew, FileAccess.Write))
            using (StreamWriter writer = new StreamWriter(output, new UTF8Encoding(true)))
                writer.Write(report.ToString());
            Console.WriteLine("\r\nРядом с программой сохранён " + name);
        } catch (Exception) {
            code = 1;
            Console.WriteLine("Не удалось сохранить отчёт. Можно прислать снимок этого окна.");
        }
        Console.WriteLine("Нажмите Enter, чтобы закрыть окно.");
        Console.ReadLine();
        return code;
    }
}

using System;
using System.Collections.Generic;
using System.IO;
using UnityEditor;
using UnityEditor.PackageManager;
using UnityEditor.PackageManager.Requests;
using UnityEngine;

namespace KeepSimple.Release
{
    [Serializable]
    internal class SignJobPackage
    {
        public string name;
        public string packageFolder;
    }

    [Serializable]
    internal class SignJob
    {
        public string ownerOrgId;
        public string outputFolder;
        public SignJobPackage[] packages;
    }

    [Serializable]
    internal class SignResultEntry
    {
        public string name;
        public string status;
        public string tarballPath;
        public string error;
    }

    [Serializable]
    internal class SignResult
    {
        public string finishedUtc;
        public string editorVersion;
        public string ownerOrgId;
        public int succeeded;
        public int failed;
        public SignResultEntry[] packages;
    }

    /// <summary>
    /// Packs staged packages into signed tarballs.
    ///
    /// Only Unity's own pack step can produce a package signature; there is no way to attach one to an
    /// existing tarball. Client.Pack's three-argument overload signs, the two-argument overload does not,
    /// and the signing one additionally requires a signed-in user token. A batch-mode Editor launched from
    /// a script has no such token and fails with "`unityInfo.upmRegistry.userToken` is required when
    /// `options.ownerOrgId` is defined", which is why this is a menu item run from an Editor opened
    /// through the Hub rather than a step release.py can drive unattended.
    ///
    /// Doing it this way also keeps every credential inside the Editor. The documented command-line
    /// alternative takes -username and -password, and command-line arguments are readable by any local
    /// process, which is the same exposure release.py already avoids for the keychain password.
    /// </summary>
    public static class UpiPacker
    {
        private const string JobRelativePath = ".release-sign/job.json";
        private const string ResultRelativePath = ".release-sign/result.json";
        private const string MenuPath = "Keep Simple/Sign Staged Packages";

        /// <summary>
        /// Application.dataPath is &lt;repo&gt;/scripts/unity/UpiPacker/Assets, so the repository root is four
        /// levels above it. Derived rather than hard-coded so moving the project does not silently break.
        /// </summary>
        private static string RepositoryRoot()
        {
            var directory = new DirectoryInfo(Application.dataPath);
            for (var level = 0; level < 4 && directory != null; level++)
            {
                directory = directory.Parent;
            }

            return directory?.FullName;
        }

        [MenuItem(MenuPath)]
        private static void SignStagedPackagesMenu()
        {
            var summary = SignStagedPackages(out var failed);
            if (failed)
            {
                EditorUtility.DisplayDialog("Signing failed", summary, "OK");
            }
            else
            {
                EditorUtility.DisplayDialog("Signing complete", summary, "OK");
            }
        }

        /// <summary>Entry point for a future unattended run, once a token source exists that is not argv.</summary>
        public static void SignStagedPackagesFromCommandLine()
        {
            var summary = SignStagedPackages(out var failed);
            Debug.Log($"UPIPACK: {summary.Replace("\n", " | ")}");
            EditorApplication.Exit(failed ? 1 : 0);
        }

        private static string SignStagedPackages(out bool failed)
        {
            failed = true;

            var repositoryRoot = RepositoryRoot();
            if (string.IsNullOrEmpty(repositoryRoot))
            {
                return "Could not locate the repository root from this project's path.";
            }

            var jobPath = Path.Combine(repositoryRoot, JobRelativePath);
            if (!File.Exists(jobPath))
            {
                return $"No signing job found at:\n{jobPath}\n\nRun release.py first; it stages the packages and writes the job.";
            }

            SignJob job;
            try
            {
                job = JsonUtility.FromJson<SignJob>(File.ReadAllText(jobPath));
            }
            catch (Exception exception)
            {
                return $"Could not read the signing job:\n{exception.Message}";
            }

            if (job == null || job.packages == null || job.packages.Length == 0)
            {
                return $"The signing job at {jobPath} lists no packages.";
            }

            if (string.IsNullOrWhiteSpace(job.ownerOrgId))
            {
                return "The signing job has no ownerOrgId. Set owner_org_id in publisher.toml.";
            }

            if (string.IsNullOrWhiteSpace(job.outputFolder))
            {
                return "The signing job has no outputFolder.";
            }

            Directory.CreateDirectory(job.outputFolder);

            var entries = new List<SignResultEntry>();
            var succeeded = 0;

            try
            {
                for (var index = 0; index < job.packages.Length; index++)
                {
                    var package = job.packages[index];
                    var label = string.IsNullOrEmpty(package.name) ? package.packageFolder : package.name;

                    EditorUtility.DisplayProgressBar(
                        "Signing packages",
                        $"{label}  ({index + 1} of {job.packages.Length})",
                        (float)index / job.packages.Length);

                    var entry = PackOne(package, job, label);
                    entries.Add(entry);
                    if (entry.status == "signed")
                    {
                        succeeded++;
                    }
                }
            }
            finally
            {
                EditorUtility.ClearProgressBar();
            }

            var result = new SignResult
            {
                finishedUtc = DateTime.UtcNow.ToString("o"),
                editorVersion = Application.unityVersion,
                ownerOrgId = job.ownerOrgId,
                succeeded = succeeded,
                failed = entries.Count - succeeded,
                packages = entries.ToArray(),
            };

            var resultPath = Path.Combine(repositoryRoot, ResultRelativePath);
            Directory.CreateDirectory(Path.GetDirectoryName(resultPath));
            File.WriteAllText(resultPath, JsonUtility.ToJson(result, true));

            failed = result.failed > 0;

            var lines = new List<string>
            {
                $"{result.succeeded} of {entries.Count} package(s) signed under organization {job.ownerOrgId}.",
                $"Editor: {result.editorVersion}",
                $"Output: {job.outputFolder}",
            };

            foreach (var entry in entries)
            {
                if (entry.status != "signed")
                {
                    lines.Add($"FAILED {entry.name}: {entry.error}");
                }
            }

            lines.Add($"Details: {resultPath}");
            return string.Join("\n", lines);
        }

        private static SignResultEntry PackOne(SignJobPackage package, SignJob job, string label)
        {
            var entry = new SignResultEntry { name = label, status = "failed" };

            if (string.IsNullOrWhiteSpace(package.packageFolder) || !Directory.Exists(package.packageFolder))
            {
                entry.error = $"package folder does not exist: {package.packageFolder}";
                return entry;
            }

            if (!File.Exists(Path.Combine(package.packageFolder, "package.json")))
            {
                entry.error = $"no package.json in {package.packageFolder}";
                return entry;
            }

            PackRequest request;
            try
            {
                request = Client.Pack(package.packageFolder, job.outputFolder, job.ownerOrgId);
            }
            catch (Exception exception)
            {
                entry.error = $"{exception.GetType().Name}: {exception.Message}";
                return entry;
            }

            // Package Manager requests advance without the Editor update loop, so a plain wait is enough;
            // this was measured in batch mode, where an unsigned pack completed after two polls.
            var deadline = DateTime.UtcNow.AddMinutes(10);
            while (!request.IsCompleted && DateTime.UtcNow < deadline)
            {
                System.Threading.Thread.Sleep(200);
            }

            if (!request.IsCompleted)
            {
                entry.error = $"timed out after 10 minutes (status {request.Status})";
                return entry;
            }

            if (request.Status == StatusCode.Failure)
            {
                entry.error = request.Error == null
                    ? "unknown failure"
                    : $"{request.Error.errorCode}: {request.Error.message}";
                return entry;
            }

            entry.status = "signed";
            entry.tarballPath = request.Result.tarballPath;
            entry.error = null;
            return entry;
        }
    }
}

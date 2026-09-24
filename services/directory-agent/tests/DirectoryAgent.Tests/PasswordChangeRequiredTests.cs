using System.DirectoryServices.Protocols;
using System.Text;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class PasswordChangeRequiredTests
{
    private const string TemporaryPassword = "temporary-isolated-reset-value";
    private const string NewPassword = "new-isolated-self-change-value";
    private const long PasswordExpired = 0x800000;

    private static ChangePassword Change(DcWorld world, string proof, string current) => new()
    {
        OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = proof, Confirmed = true,
        SubjectSid = world.Primary.Data.SubjectSid, CurrentPassword = current, NewPassword = NewPassword
    };

    private static byte[][] AssertChange(DirectoryRequest native, Guid user, string current)
    {
        var modify = Assert.IsType<ModifyRequest>(native);
        Assert.Equal(LdapNames.GuidBinding(user), modify.DistinguishedName);
        Assert.Equal(2, modify.Modifications.Count);
        Assert.Equal(DirectoryAttributeOperation.Delete, modify.Modifications[0].Operation);
        Assert.Equal(DirectoryAttributeOperation.Add, modify.Modifications[1].Operation);
        var buffers = modify.Modifications.Cast<DirectoryAttributeModification>().Select(part =>
        {
            Assert.Equal("unicodePwd", part.Name);
            return Assert.IsType<byte[]>(Assert.Single(part.Cast<object>()));
        }).ToArray();
        Assert.Equal("\"" + current + "\"", Encoding.Unicode.GetString(buffers[0]));
        Assert.Equal("\"" + NewPassword + "\"", Encoding.Unicode.GetString(buffers[1]));
        return buffers;
    }

    [Theory]
    [InlineData("success", 0)]
    [InlineData("success", PasswordExpired)]
    [InlineData("wrong_old", PasswordExpired)]
    [InlineData("policy", PasswordExpired)]
    [InlineData("unknown", PasswordExpired)]
    public async Task ChangeRequiredUsesOneOldNewModifyAndNeverProbesResetsOrRetries(string outcome, long computed)
    {
        using var world = new DcWorld();
        world.Primary.Data.Descriptor = V2Tests.Sd();
        world.Primary.Data.PasswordLastSet = 0;
        world.Primary.Data.ComputedControl = computed;
        var detail = world.Gateway.Get(world.User);
        Assert.Equal(["0"], Assert.Single(detail.Attributes, a => a.Name == "pwdLastSet").Values);
        var current = outcome == "wrong_old" ? "wrong-isolated-old-value" : TemporaryPassword;
        var request = Change(world, detail.Version, current);
        byte[][] buffers = [];
        world.Primary.OnWrite = native =>
        {
            buffers = AssertChange(native, world.User, current);
            var receivedOld = Encoding.Unicode.GetString(buffers[0]);
            if (outcome == "wrong_old")
            {
                Assert.NotEqual("\"" + TemporaryPassword + "\"", receivedOld);
                return WriteOutcome.Rejected;
            }
            Assert.Equal("\"" + TemporaryPassword + "\"", receivedOld);
            return outcome switch
            {
                "success" => WriteOutcome.Success,
                "policy" => WriteOutcome.Rejected,
                "unknown" => throw new LdapException(85, "isolated-provider-diagnostic"),
                _ => throw new InvalidOperationException("Unexpected test outcome.")
            };
        };
        var opens = world.Server.TotalOpens;
        var result = await world.Coordinator.Execute(world.Actor, world.User, request);
        var expectedStatus = outcome == "success" ? "succeeded" : outcome == "unknown" ? "unknown" : "failed";
        Assert.Equal(expectedStatus, result.Status);
        Assert.Equal("password_change", result.Action);
        Assert.Equal(["unicodePwd"], result.AttributeNames);
        Assert.Equal(opens + 1, world.Server.TotalOpens);
        Assert.Equal(0, world.Secondary.Opens);
        Assert.Equal(1, world.Server.TotalWrites);
        Assert.Equal(2, buffers.Length);
        Assert.All(buffers.SelectMany(b => b), value => Assert.Equal((byte)0, value));
        Assert.DoesNotContain(world.Primary.Data.Session.Searches.SelectMany(s => s.Attributes), a => a == "unicodePwd");

        world.Primary.Offline = true;
        world.Gateway.Get(world.User);
        opens = world.Server.TotalOpens;
        Assert.Equal(expectedStatus, (await world.Coordinator.Execute(world.Actor, world.User, request)).Status);
        Assert.Equal(opens, world.Server.TotalOpens);
        Assert.Equal(1, world.Server.TotalWrites);
        Assert.Equal(0, world.Secondary.Writes);
        foreach (var path in Directory.EnumerateFiles(world.Journal.DirectoryPath))
        {
            var contents = Encoding.Latin1.GetString(File.ReadAllBytes(path));
            Assert.DoesNotContain(current, contents);
            Assert.DoesNotContain(NewPassword, contents);
        }
        Assert.DoesNotContain(world.Logs.Messages, message =>
            message.Contains(current) || message.Contains(NewPassword) || message.Contains("isolated-provider-diagnostic"));
    }

    [Theory]
    [InlineData(514, "O:SYG:SYD:(A;;CR;;;WD)")]
    [InlineData(512, "O:SYG:SYD:(D;;CR;;;PS)(A;;CR;;;WD)")]
    public async Task TemporaryPasswordDoesNotBypassDisabledStateOrChangePasswordDeny(long control, string descriptor)
    {
        using var world = new DcWorld();
        world.Primary.Data.PasswordLastSet = 0;
        world.Primary.Data.ComputedControl = PasswordExpired;
        world.Primary.Data.UserAccountControl = control;
        world.Primary.Data.Descriptor = V2Tests.Sd(descriptor);
        var request = Change(world, world.Gateway.Get(world.User).Version, TemporaryPassword);
        var error = await Assert.ThrowsAsync<AgentException>(() => world.Coordinator.Execute(world.Actor, world.User, request));
        Assert.Equal("password_change_not_permitted", error.Code);
        Assert.Equal(0, world.Server.TotalWrites);
        Assert.Equal(0, world.Secondary.Opens);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
    }

    [Fact]
    public async Task AssistedResetThenFreshOwnReviewUsesTemporaryPasswordWithoutAnotherReset()
    {
        using var world = new DcWorld();
        world.Primary.Data.Descriptor = V2Tests.Sd();
        var reset = new ResetPassword
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = world.Gateway.Get(world.User).Version,
            Confirmed = true, NewPassword = TemporaryPassword
        };
        var submitted = 0;
        world.Primary.OnWrite = native =>
        {
            if (submitted++ == 0)
            {
                var modify = Assert.IsType<ModifyRequest>(native);
                Assert.Equal(2, modify.Modifications.Count);
                Assert.Equal("unicodePwd", modify.Modifications[0].Name);
                Assert.Equal(DirectoryAttributeOperation.Replace, modify.Modifications[0].Operation);
                Assert.Equal("\"" + TemporaryPassword + "\"", Encoding.Unicode.GetString((byte[])modify.Modifications[0][0]));
                Assert.Equal("pwdLastSet", modify.Modifications[1].Name);
                Assert.Equal(DirectoryAttributeOperation.Replace, modify.Modifications[1].Operation);
                Assert.Equal("0", modify.Modifications[1][0]);
                world.Primary.Data.PasswordLastSet = 0;
                world.Primary.Data.ComputedControl = PasswordExpired;
            }
            else
            {
                Assert.Equal(2, submitted);
                AssertChange(native, world.User, TemporaryPassword);
            }
            world.Primary.Data.Version = (long.Parse(world.Primary.Data.Version) + 1).ToString();
            return WriteOutcome.Success;
        };
        Assert.Equal("succeeded", (await world.Coordinator.Execute(Guid.NewGuid(), world.User, reset)).Status);
        var fresh = world.Gateway.Get(world.User);
        Assert.NotEqual(reset.ExpectedVersion, fresh.Version);
        Assert.Equal(["0"], Assert.Single(fresh.Attributes, a => a.Name == "pwdLastSet").Values);
        var change = Change(world, fresh.Version, TemporaryPassword);
        Assert.Equal("succeeded", (await world.Coordinator.Execute(world.Actor, world.User, change)).Status);
        Assert.Equal(2, submitted);
        Assert.Equal(2, world.Server.TotalWrites);
        Assert.Equal(0, world.Secondary.Opens);
    }
}

using Xunit;

namespace MyGame;

public class GameCoreTests
{
    private static readonly InputEvent[] Sample =
    [
        new(1, 0, "R"), new(2, 0, "R"), new(3, 0, "D"), new(4, 0, "R"),
        new(5, 0, "U"), new(6, 0, "L"), new(7, 0, "D"),
    ];

    [Fact]
    public void SampleReplayEndsAtExpectedPosition()
    {
        ReplayResult result = GameCore.Replay(new(1, 60, 0, Sample), 7);

        Assert.Null(result.Error);
        Assert.Equal(new Snapshot(1, 7, 0, 10, 9), result.Final);
        Assert.Equal(new Frame(1, 7, 64, 32, 10, 9), result.Frame);
    }

    [Fact]
    public void InvalidActionLeavesStateUnchanged()
    {
        Snapshot start = GameCore.Start(0);

        GameError? error = GameCore.Tick(start, [new(1, 0, "?")], out Snapshot next);

        Assert.Equal(new GameError("INVALID_INPUT", "input", 1), error);
        Assert.Equal(start, next);
    }

    [Fact]
    public void OutOfOrderSequenceIsRejected()
    {
        Snapshot start = GameCore.Start(0);

        GameError? error = GameCore.Tick(start, [new(1, 1, "R")], out Snapshot next);

        Assert.Equal(new GameError("INVALID_INPUT_ORDER", "input", 1), error);
        Assert.Equal(start, next);
    }

    [Fact]
    public void CheckpointResumeMatchesStraightRun()
    {
        Snapshot state = GameCore.Start(0);
        for (int tick = 1; tick <= 3; tick++)
            Assert.Null(GameCore.Tick(state, [Sample[tick - 1]], out state));
        Snapshot checkpoint = state;
        for (int tick = 4; tick <= 7; tick++)
            Assert.Null(GameCore.Tick(checkpoint, [Sample[tick - 1]], out checkpoint));

        Assert.Equal(GameCore.Replay(new(1, 60, 0, Sample), 7).Final, checkpoint);
    }

    [Fact]
    public void UnsupportedVersionIsReported()
    {
        ReplayResult result = GameCore.Replay(new(2, 60, 0, Sample), 7);

        Assert.Equal(new GameError("UNSUPPORTED_CONFIG", "init", null), result.Error);
    }
}

namespace MyGame;

/// <summary>
/// Sample gameplay script: edit <see cref="StepSize"/> and rebuild to see the sprite move farther.
/// Scripts are plain C# in the core assembly. The template does not define a script API.
/// </summary>
public static class PlayerScript
{
    public const int StepSize = 1;

    public static (int Dx, int Dy) Move(string action) => action switch
    {
        "R" => (StepSize, 0),
        "L" => (-StepSize, 0),
        "D" => (0, StepSize),
        "U" => (0, -StepSize),
        _ => (0, 0),
    };
}

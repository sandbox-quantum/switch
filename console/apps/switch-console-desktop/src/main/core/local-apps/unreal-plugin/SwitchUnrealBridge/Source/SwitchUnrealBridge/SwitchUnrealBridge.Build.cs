using UnrealBuildTool;

public class SwitchUnrealBridge : ModuleRules
{
    public SwitchUnrealBridge(ReadOnlyTargetRules Target) : base(Target)
    {
        PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

        PublicDependencyModuleNames.AddRange(new string[]
        {
            "Core",
            "CoreUObject",
            "Engine",
        });

        PrivateDependencyModuleNames.AddRange(new string[]
        {
            "UnrealEd",
            "Slate",
            "SlateCore",
            "WebSockets",
            "Json",
            "JsonUtilities",
            "AssetRegistry",
            "AssetTools",
            "LevelEditor",
            "ContentBrowser",
            "PythonScriptPlugin",
            "ImageWrapper",
            "AsyncFunctionResult",
        });
    }
}

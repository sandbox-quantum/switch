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
        });

        if (Target.Version.MajorVersion > 5 ||
            (Target.Version.MajorVersion == 5 && Target.Version.MinorVersion >= 9))
        {
            PrivateDependencyModuleNames.Add("AsyncFunctionResult");
            PrivateDefinitions.Add("WITH_SWITCH_FAB_TOOLSET=1");
        }
        else
        {
            PrivateDefinitions.Add("WITH_SWITCH_FAB_TOOLSET=0");
        }
    }
}

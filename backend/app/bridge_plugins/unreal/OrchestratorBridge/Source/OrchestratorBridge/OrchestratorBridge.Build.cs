using UnrealBuildTool;

public class OrchestratorBridge : ModuleRules
{
	public OrchestratorBridge(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(new string[]
		{
			"Core",
			"CoreUObject",
			"Engine",
			"DeveloperSettings",
		});

		PrivateDependencyModuleNames.AddRange(new string[]
		{
			"UnrealEd",
			"Slate",
			"SlateCore",
			"InputCore",
			"ToolMenus",
			"ContentBrowser",
			"AssetTools",
			"AssetRegistry",
			"WebSockets",
			"HTTP",
			"ImageCore",
			"RenderCore",
			"RHI",
			"Json",
			"Settings",
			"GLTFExporter",
			"HairStrandsCore",
		});

		if (IsPixelStreaming2Enabled(Target))
		{
			PrivateDefinitions.Add("WITH_ORCHESTRATOR_PIXELSTREAMING2=1");
			PrivateIncludePathModuleNames.AddRange(new string[]
			{
				"PixelStreaming2",
				"PixelStreaming2Core",
				"PixelStreaming2Editor",
				"PixelStreaming2Servers",
				"PixelStreaming2Settings",
				"PixelCapture",
			});
		}
		else
		{
			PrivateDefinitions.Add("WITH_ORCHESTRATOR_PIXELSTREAMING2=0");
		}
	}

	private static bool IsPixelStreaming2Enabled(ReadOnlyTargetRules Target)
	{
		if (Target.Type != TargetType.Editor)
		{
			return false;
		}
		foreach (string Disabled in Target.DisablePlugins)
		{
			if (string.Equals(Disabled, "PixelStreaming2", System.StringComparison.OrdinalIgnoreCase))
			{
				return false;
			}
		}
		try
		{
			PluginInfo Plugin = UnrealBuildTool.Plugins.GetPlugin("PixelStreaming2");
			if (Plugin == null || !Plugin.Descriptor.SupportsTargetPlatform(Target.Platform))
			{
				return false;
			}
			foreach (string Enabled in Target.EnablePlugins)
			{
				if (string.Equals(Enabled, "PixelStreaming2", System.StringComparison.OrdinalIgnoreCase))
				{
					return true;
				}
			}
			ProjectDescriptor Project = Target.ProjectFile != null ? ProjectDescriptor.FromFile(Target.ProjectFile) : null;
			return UnrealBuildTool.Plugins.IsPluginEnabledForTarget(Plugin, Project, Target.Platform, Target.Configuration, Target.Type);
		}
		catch (System.Exception)
		{
			return false;
		}
	}
}

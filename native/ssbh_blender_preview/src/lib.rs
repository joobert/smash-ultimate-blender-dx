//! Offscreen Smash Ultimate renderer for Blender.
//!
//! Loads the same model folders as SSBH Studio (its `ssbh_wgpu`) and writes RGBA
//! frames for a Python `RenderEngine` to blit. Pose comes from Blender bone
//! world matrices, not from converting Blender meshes.

use futures::executor::block_on;
use glam::{Mat4, Vec4};
use ssbh_wgpu::{
    load_render_models, CameraTransforms, ModelFolder, ModelRenderOptions, RenderModel,
    RenderSettings, SharedRenderData, SkinningSettings, SsbhRenderer, REQUIRED_FEATURES, REQUIRED_LIMITS,
};
#[cfg(windows)]
mod gpu_share;

use image::{
    Delay, Frame, RgbaImage,
    codecs::gif::{GifEncoder, Repeat},
};
use std::{
    collections::HashMap,
    ffi::{c_char, CStr, CString},
    fs::File,
    io::BufWriter,
    path::{Path, PathBuf},
    ptr,
    sync::mpsc::{self, Receiver, TryRecvError},
    sync::Mutex,
};
use wgpu::{
    BufferUsages, DeviceDescriptor, Extent3d, InstanceDescriptor, PowerPreference,
    RequestAdapterOptions, TextureDescriptor, TextureDimension, TextureFormat, TextureUsages,
};

// Same format SSBH Studio uses for screenshots.
const SURFACE_FORMAT: TextureFormat = TextureFormat::Rgba8UnormSrgb;
/// Reads the output's sRGB bytes as they are, for the OpenGL share.
const RAW_FORMAT: TextureFormat = TextureFormat::Rgba8Unorm;
const MIN_SIZE: u32 = 8;
const MAX_SIZE: u32 = 4096;
const SCALE_U8_TO_F32: [f32; 256] = {
    let mut lut = [0.0f32; 256];
    let mut i = 0;
    while i < 256 {
        lut[i] = i as f32 / 255.0;
        i += 1;
    }
    lut
};

static LAST_ERROR: Mutex<Option<CString>> = Mutex::new(None);

struct OutputTargets {
    texture: wgpu::Texture,
    view: wgpu::TextureView,
    raw_view: wgpu::TextureView,
    /// Created by the first readback; the OpenGL share never needs them.
    readbacks: [Option<wgpu::Buffer>; 2],
    padded_bpr: u32,
}

/// Inputs of the per-model lighting uniforms: frame, lighting serial, model serial.
type ObjectKey = (u32, u64, u64);

#[cfg(windows)]
struct UnormBlit {
    pipeline: wgpu::RenderPipeline,
    bind_layout: wgpu::BindGroupLayout,
}

/// Per-model pre-indexed lookups built once on load so hot per-frame updates
/// avoid rebuilding HashMaps, recomputing rest inverses, or scanning meshes.
struct ModelCache {
    rest_inv: Vec<Mat4>,
    bone_index_by_name: HashMap<String, usize>,
    mesh_by_name: HashMap<String, Vec<usize>>,
    mat_lower: HashMap<String, Vec<usize>>,
    mat_norm: HashMap<String, Vec<usize>>,
}

impl ModelCache {
    fn build(folder: &ModelFolder, render_model: &RenderModel) -> Self {
        let mut rest_inv = Vec::new();
        let mut bone_index_by_name = HashMap::new();
        if let Some(skel) = folder.find_skel() {
            let max_bones = skel.bones.len().min(512);
            rest_inv.reserve(max_bones);
            bone_index_by_name.reserve(max_bones);
            for (i, bone) in skel.bones.iter().enumerate().take(max_bones) {
                let world = skel
                    .calculate_world_transform(bone)
                    .unwrap_or(Mat4::IDENTITY);
                rest_inv.push(world.inverse());
                bone_index_by_name.insert(bone.name.clone(), i);
            }
        }
        let mut mesh_by_name: HashMap<String, Vec<usize>> =
            HashMap::with_capacity(render_model.meshes.len());
        for (i, mesh) in render_model.meshes.iter().enumerate() {
            mesh_by_name.entry(mesh.name.clone()).or_default().push(i);
        }
        let mut mat_lower: HashMap<String, Vec<usize>> = HashMap::new();
        let mut mat_norm: HashMap<String, Vec<usize>> = HashMap::new();
        if let Some(matl) = folder.find_matl() {
            for (i, entry) in matl.entries.iter().enumerate() {
                mat_lower
                    .entry(trim_blender_suffix(&entry.material_label).to_ascii_lowercase())
                    .or_default()
                    .push(i);
                mat_norm
                    .entry(normalize_mat_label(&entry.material_label))
                    .or_default()
                    .push(i);
            }
        }
        Self {
            rest_inv,
            bone_index_by_name,
            mesh_by_name,
            mat_lower,
            mat_norm,
        }
    }
}

pub struct Preview {
    models: Vec<ModelFolder>,
    render_models: Vec<RenderModel>,
    model_caches: Vec<ModelCache>,
    bone_order_map: Vec<Vec<(usize, usize)>>,
    primary_count: usize,
    renderer: SsbhRenderer,
    shared: SharedRenderData,
    output: OutputTargets,
    width: u32,
    height: u32,
    scale: f32,
    loaded_path: String,
    queue: wgpu::Queue,
    device: wgpu::Device,
    adapter: wgpu::Adapter,
    slots: [Option<Receiver<Result<(), wgpu::BufferAsyncError>>>; 2],
    cached: Vec<u8>,
    #[cfg(windows)]
    gpu_share: Option<gpu_share::GpuShare>,
    #[cfg(windows)]
    gpu_tex: Option<wgpu::Texture>,
    #[cfg(windows)]
    gpu_view: Option<wgpu::TextureView>,
    #[cfg(windows)]
    unorm_blit: Option<UnormBlit>,
    #[cfg(windows)]
    gpu_blit_bg: Option<wgpu::BindGroup>,
    #[cfg(windows)]
    gpu_presubmitted: bool,
    lighting: Option<ssbh_data::anim_data::AnimData>,
    lighting_frame: f32,
    lighting_serial: u64,
    models_serial: u64,
    uploaded_object_key: Option<ObjectKey>,
    settings: RenderSettings,
    clear_rgba: [f64; 4],
    matl_overrides: HashMap<(usize, String), ssbh_data::matl_data::MatlEntryData>,
    material_anim_path: String,
    material_anim: Option<ssbh_data::anim_data::AnimData>,
}

fn set_error(msg: impl AsRef<str>) {
    let text = msg.as_ref().replace('\0', "");
    if let Ok(c) = CString::new(text) {
        if let Ok(mut slot) = LAST_ERROR.lock() {
            *slot = Some(c);
        }
    }
}

fn clear_error() {
    if let Ok(mut slot) = LAST_ERROR.lock() {
        *slot = None;
    }
}

fn padded_bytes_per_row(width: u32) -> u32 {
    let unpadded = width.saturating_mul(4);
    let align = wgpu::COPY_BYTES_PER_ROW_ALIGNMENT;
    unpadded.div_ceil(align) * align
}

fn clamp_size(value: u32) -> u32 {
    value.clamp(MIN_SIZE, MAX_SIZE)
}

fn create_output(device: &wgpu::Device, width: u32, height: u32) -> OutputTargets {
    let width = clamp_size(width);
    let height = clamp_size(height);
    let padded_bpr = padded_bytes_per_row(width);
    let texture = device.create_texture(&TextureDescriptor {
        label: Some("ssbh_blender_preview_color"),
        size: Extent3d {
            width,
            height,
            depth_or_array_layers: 1,
        },
        mip_level_count: 1,
        sample_count: 1,
        dimension: TextureDimension::D2,
        format: SURFACE_FORMAT,
        usage: TextureUsages::RENDER_ATTACHMENT
            | TextureUsages::COPY_SRC
            | TextureUsages::TEXTURE_BINDING,
        view_formats: &[RAW_FORMAT],
    });
    let view = texture.create_view(&wgpu::TextureViewDescriptor::default());
    let raw_view = texture.create_view(&wgpu::TextureViewDescriptor {
        format: Some(RAW_FORMAT),
        ..Default::default()
    });
    OutputTargets {
        texture,
        view,
        raw_view,
        readbacks: [None, None],
        padded_bpr,
    }
}

fn mat4_from_cols(ptr: *const f32) -> Mat4 {
    let slice = unsafe { std::slice::from_raw_parts(ptr, 16) };
    let mut cols = [0.0f32; 16];
    cols.copy_from_slice(slice);
    Mat4::from_cols_array(&cols)
}

#[cfg(windows)]
fn create_unorm_blit(device: &wgpu::Device, dst_format: TextureFormat) -> UnormBlit {
    let shader = device.create_shader_module(wgpu::ShaderModuleDescriptor {
        label: Some("ssbh_unorm_blit"),
        source: wgpu::ShaderSource::Wgsl(
            r#"
@group(0) @binding(0) var src: texture_2d<f32>;

@vertex
fn vs(@builtin(vertex_index) vi: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((vi << 1u) & 2u), f32(vi & 2u));
    return vec4<f32>(uv * 2.0 - 1.0, 0.0, 1.0);
}

@fragment
fn fs(@builtin(position) pos: vec4<f32>) -> @location(0) vec4<f32> {
    // Premultiplied sRGB bytes, unchanged. The OpenGL shader decodes them, so
    // dark colors keep their precision in 8 bits.
    return textureLoad(src, vec2<i32>(pos.xy), 0);
}
"#
            .into(),
        ),
    });
    let bind_layout = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
        label: Some("ssbh_unorm_blit_layout"),
        entries: &[wgpu::BindGroupLayoutEntry {
            binding: 0,
            visibility: wgpu::ShaderStages::FRAGMENT,
            ty: wgpu::BindingType::Texture {
                sample_type: wgpu::TextureSampleType::Float { filterable: false },
                view_dimension: wgpu::TextureViewDimension::D2,
                multisampled: false,
            },
            count: None,
        }],
    });
    let pipeline_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
        label: Some("ssbh_unorm_blit_pl"),
        bind_group_layouts: &[Some(&bind_layout)],
        immediate_size: 0,
    });
    let pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
        label: Some("ssbh_unorm_blit_pipe"),
        layout: Some(&pipeline_layout),
        vertex: wgpu::VertexState {
            module: &shader,
            entry_point: Some("vs"),
            compilation_options: Default::default(),
            buffers: &[],
        },
        fragment: Some(wgpu::FragmentState {
            module: &shader,
            entry_point: Some("fs"),
            compilation_options: Default::default(),
            targets: &[Some(wgpu::ColorTargetState {
                format: dst_format,
                blend: None,
                write_mask: wgpu::ColorWrites::ALL,
            })],
        }),
        primitive: wgpu::PrimitiveState::default(),
        depth_stencil: None,
        multisample: wgpu::MultisampleState::default(),
        multiview_mask: None,
        cache: None,
    });
    UnormBlit {
        pipeline,
        bind_layout,
    }
}

/// The viewport only draws the normal materials, so do not compile shaders for the
/// metamon (Ditto), light and dark (Final Smash) sets.
fn drop_unused_materials(folder: &mut ModelFolder) {
    if !folder.matls.iter().any(|(name, _)| name == "model.numatb") {
        return; // The renderer falls back to whatever set the folder has.
    }
    folder.matls.retain(|(name, _)| {
        !["metamon_model.numatb", "light_model.numatb", "dark_model.numatb"]
            .contains(&name.as_str())
    });
}

fn prefix_model_bones(folder: &mut ModelFolder, prefix: &str) {
    if prefix.is_empty() {
        return;
    }
    for (_, skel) in &mut folder.skels {
        let Some(skel) = skel else {
            continue;
        };
        for bone in &mut skel.bones {
            if !bone.name.starts_with(prefix) {
                bone.name.insert_str(0, prefix);
            }
        }
    }
    for (_, mesh) in &mut folder.meshes {
        let Some(mesh) = mesh else {
            continue;
        };
        for obj in &mut mesh.objects {
            if !obj.parent_bone_name.is_empty() && !obj.parent_bone_name.starts_with(prefix) {
                obj.parent_bone_name.insert_str(0, prefix);
            }
            for inf in &mut obj.bone_influences {
                if !inf.bone_name.starts_with(prefix) {
                    inf.bone_name.insert_str(0, prefix);
                }
            }
        }
    }
    folder.hlpbs.clear();
}

impl Preview {
    fn new() -> Result<Self, String> {
        // Parse the shader database while the GPU device is created.
        ssbh_wgpu::shader_database::ShaderDatabase::prewarm();
        // Blender's viewport is OpenGL. Probing extra backends from this
        // process can crash NVIDIA's Windows driver, so stay on DX12 there.
        // Linux uses Vulkan; macOS uses Metal.
        let backends = if cfg!(windows) {
            wgpu::Backends::DX12
        } else if cfg!(target_os = "macos") {
            wgpu::Backends::METAL
        } else {
            wgpu::Backends::VULKAN
        };
        let instance = wgpu::Instance::new(InstanceDescriptor {
            backends,
            ..InstanceDescriptor::new_without_display_handle()
        });
        let adapter = block_on(instance.request_adapter(&RequestAdapterOptions {
            power_preference: PowerPreference::HighPerformance,
            ..Default::default()
        }))
        .map_err(|e| format!("No GPU adapter for ssbh_wgpu: {e}"))?;

        let (device, queue) = block_on(adapter.request_device(&DeviceDescriptor {
            required_features: REQUIRED_FEATURES,
            required_limits: REQUIRED_LIMITS,
            // One fighter needs far less than the large blocks wgpu reserves by default.
            memory_hints: wgpu::MemoryHints::MemoryUsage,
            ..Default::default()
        }))
        .map_err(|e| format!("request_device failed: {e}"))?;

        let width = 64;
        let height = 64;
        let scale = 1.0;
        let shared = SharedRenderData::new(&device, &queue);
        let mut renderer = SsbhRenderer::new(
            &device,
            &queue,
            width,
            height,
            scale,
            [0.0, 0.0, 0.0, 0.0],
            SURFACE_FORMAT,
        );
        // SSBH Studio's defaults: shaded, with bloom and shadows.
        let settings = RenderSettings::default();
        renderer.update_render_settings(&queue, &settings);
        let output = create_output(&device, width, height);
        Ok(Self {
            models: Vec::new(),
            render_models: Vec::new(),
            model_caches: Vec::new(),
            bone_order_map: Vec::new(),
            primary_count: 0,
            renderer,
            shared,
            output,
            width,
            height,
            scale,
            loaded_path: String::new(),
            queue,
            device,
            adapter,
            slots: [None, None],
            cached: Vec::new(),
            #[cfg(windows)]
            gpu_share: None,
            #[cfg(windows)]
            gpu_tex: None,
            #[cfg(windows)]
            gpu_view: None,
            #[cfg(windows)]
            unorm_blit: None,
            #[cfg(windows)]
            gpu_blit_bg: None,
            #[cfg(windows)]
            gpu_presubmitted: false,
            lighting: None,
            lighting_frame: 0.0,
            lighting_serial: 0,
            models_serial: 0,
            uploaded_object_key: None,
            settings,
            clear_rgba: [0.0, 0.0, 0.0, 0.0],
            matl_overrides: HashMap::new(),
            material_anim_path: String::new(),
            material_anim: None,
        })
    }

    fn try_attach_gpu_share(&mut self, width: u32, height: u32) {
        #[cfg(windows)]
        {
            self.gpu_share = None;
            self.gpu_tex = None;
            self.gpu_view = None;
            self.gpu_blit_bg = None;
            self.gpu_presubmitted = false;
            match gpu_share::GpuShare::create(
                &self.adapter,
                &self.device,
                &self.queue,
                width,
                height,
            ) {
                Ok((texture, share)) => {
                    let blit = self
                        .unorm_blit
                        .get_or_insert_with(|| create_unorm_blit(&self.device, share.wgpu_format()));
                    let gpu_view = texture.create_view(&wgpu::TextureViewDescriptor::default());
                    let gpu_blit_bg = self.device.create_bind_group(&wgpu::BindGroupDescriptor {
                        label: Some("ssbh_unorm_blit_bg"),
                        layout: &blit.bind_layout,
                        entries: &[wgpu::BindGroupEntry {
                            binding: 0,
                            resource: wgpu::BindingResource::TextureView(&self.output.raw_view),
                        }],
                    });
                    self.gpu_view = Some(gpu_view);
                    self.gpu_blit_bg = Some(gpu_blit_bg);
                    self.gpu_tex = Some(texture);
                    self.gpu_share = Some(share);
                }
                Err(err) => {
                    set_error(format!("GPU present unavailable: {err}"));
                    self.gpu_share = None;
                    self.gpu_tex = None;
                    self.gpu_view = None;
                    self.unorm_blit = None;
                    self.gpu_blit_bg = None;
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = (width, height);
        }
    }

    fn resize(&mut self, width: u32, height: u32, scale: f32) {
        let width = clamp_size(width);
        let height = clamp_size(height);
        let scale = if scale.is_finite() && scale > 0.0 {
            scale
        } else {
            1.0
        };
        if self.width == width && self.height == height && (self.scale - scale).abs() < 0.001 {
            return;
        }
        self.wait_pending();
        self.renderer
            .resize(&self.device, &self.queue, width, height, scale);
        self.output = create_output(&self.device, width, height);
        #[cfg(windows)]
        {
            self.gpu_presubmitted = false;
            let size_changed = self.width != width || self.height != height;
            if !size_changed && self.gpu_share.is_some() && self.gpu_tex.is_some() {
                // Scale-only change: the shared texture keeps its size; just rebind
                // the blit to the recreated output view.
                if let Some(blit) = self.unorm_blit.as_ref() {
                    self.gpu_blit_bg =
                        Some(self.device.create_bind_group(&wgpu::BindGroupDescriptor {
                            label: Some("ssbh_unorm_blit_bg"),
                            layout: &blit.bind_layout,
                            entries: &[wgpu::BindGroupEntry {
                                binding: 0,
                                resource: wgpu::BindingResource::TextureView(&self.output.raw_view),
                            }],
                        }));
                }
            } else if let Some(share) = self.gpu_share.as_mut() {
                // Drop old wgpu view/texture before creating the resized shared texture.
                self.gpu_view = None;
                self.gpu_tex = None;
                self.gpu_blit_bg = None;
                match share.resize(&self.device, width, height) {
                    Ok(texture) => {
                        let fmt = share.wgpu_format();
                        let blit = self
                            .unorm_blit
                            .get_or_insert_with(|| create_unorm_blit(&self.device, fmt));
                        let gpu_view =
                            texture.create_view(&wgpu::TextureViewDescriptor::default());
                        let gpu_blit_bg =
                            self.device.create_bind_group(&wgpu::BindGroupDescriptor {
                                label: Some("ssbh_unorm_blit_bg"),
                                layout: &blit.bind_layout,
                                entries: &[wgpu::BindGroupEntry {
                                    binding: 0,
                                    resource: wgpu::BindingResource::TextureView(
                                        &self.output.raw_view,
                                    ),
                                }],
                            });
                        self.gpu_view = Some(gpu_view);
                        self.gpu_blit_bg = Some(gpu_blit_bg);
                        self.gpu_tex = Some(texture);
                    }
                    Err(_) => {
                        self.gpu_share = None;
                        self.gpu_tex = None;
                        self.gpu_view = None;
                        self.gpu_blit_bg = None;
                    }
                }
            }
        }
        self.width = width;
        self.height = height;
        self.scale = scale;
        self.cached.clear();
    }

    fn load_folder(&mut self, path: &Path) -> Result<(), String> {
        if !path.is_dir() {
            return Err(format!("Model folder not found: {}", path.display()));
        }
        let mut folder = ModelFolder::load_folder(path);
        drop_unused_materials(&mut folder);
        if folder.find_mesh().is_none() {
            return Err(format!(
                "No .numshb in {}. Import a Smash model first.",
                path.display()
            ));
        }
        let render_models = load_render_models(
            &self.device,
            &self.queue,
            std::iter::once(&folder),
            &self.shared,
            &self.settings,
        );
        self.model_caches = render_models
            .iter()
            .map(|rm| ModelCache::build(&folder, rm))
            .collect();
        self.render_models = render_models;
        self.models = vec![folder];
        self.models_serial += 1;
        self.bone_order_map.clear();
        self.primary_count = 1;
        self.loaded_path = path.to_string_lossy().into_owned();
        self.matl_overrides.clear();
        Ok(())
    }

    fn load_extra_folder(&mut self, path: &Path, bone_prefix: &str) -> Result<(), String> {
        if !path.is_dir() {
            return Err(format!("Extra model folder not found: {}", path.display()));
        }
        let mut folder = ModelFolder::load_folder(path);
        drop_unused_materials(&mut folder);
        if folder.find_mesh().is_none() {
            return Err(format!("No .numshb in extra folder {}", path.display()));
        }
        prefix_model_bones(&mut folder, bone_prefix);
        let added = load_render_models(
            &self.device,
            &self.queue,
            std::iter::once(&folder),
            &self.shared,
            &self.settings,
        );
        if added.is_empty() {
            return Err(format!("ssbh_wgpu did not load extra folder {}", path.display()));
        }
        for rm in &added {
            self.model_caches.push(ModelCache::build(&folder, rm));
        }
        self.render_models.extend(added);
        self.models.push(folder);
        self.models_serial += 1;
        self.bone_order_map.clear();
        Ok(())
    }

    fn clear_extra_models(&mut self) {
        let keep = self.primary_count.min(self.models.len());
        self.models.truncate(keep);
        self.render_models.truncate(keep);
        self.model_caches.truncate(keep);
        self.bone_order_map.clear();
        self.matl_overrides.retain(|(idx, _), _| *idx < keep);
    }

    fn set_camera(
        &mut self,
        view: Mat4,
        proj: Mat4,
        camera_pos: Vec4,
        width: f32,
        height: f32,
        scale: f32,
    ) {
        // Python may pull lighting back in ortho without moving the view, so
        // Smash meshes stay aligned with Blender overlays.
        let camera_pos = if camera_pos.length_squared() > 1e-8 {
            camera_pos
        } else {
            view.inverse().w_axis
        };
        let mvp = proj * view;
        let transforms = CameraTransforms {
            model_view_matrix: view,
            projection_matrix: proj,
            mvp_matrix: mvp,
            mvp_inv_matrix: mvp.inverse(),
            camera_pos,
            screen_dimensions: glam::vec4(width, height, scale, 0.0),
        };
        self.renderer.update_camera(&self.queue, transforms);
    }

    fn set_clear_color(&mut self, r: f64, g: f64, b: f64, a: f64) {
        self.clear_rgba = [r, g, b, a];
        self.renderer.set_clear_color([r, g, b, a]);
    }

    fn load_lighting(&mut self, path: &Path) -> Result<(), String> {
        let data = ssbh_data::anim_data::AnimData::from_file(path)
            .map_err(|e| format!("Failed to load lighting: {e}"))?;
        self.lighting = Some(data);
        self.lighting_serial += 1;
        Ok(())
    }

    fn clear_lighting(&mut self) {
        self.lighting = None;
        self.lighting_serial += 1;
    }

    /// `#replace_cubemap` for every material, as SSBH Studio's Stage Lighting window sets it.
    fn load_stage_cube_map(&mut self, path: &Path) -> Result<(), String> {
        let nutexb = ssbh_wgpu::NutexbFile::read_from_file(path)
            .map_err(|e| format!("Failed to load cube map {}: {e}", path.display()))?;
        // ssbh_wgpu ignores anything that isn't a cube map without saying so.
        if nutexb.footer.layer_count != 6 {
            return Err(format!(
                "{} is not a cube map ({} layers)",
                path.display(),
                nutexb.footer.layer_count
            ));
        }
        self.shared.update_stage_cube_map(&self.device, &self.queue, &nutexb);
        self.recreate_all_materials();
        Ok(())
    }

    fn clear_stage_cube_map(&mut self) {
        self.shared.reset_stage_cube_map(&self.device, &self.queue);
        self.recreate_all_materials();
    }

    /// Materials hold their textures, so a new cube map needs them rebuilt.
    /// Parameter overrides (material anims, custom vectors) are re-applied after.
    fn recreate_all_materials(&mut self) {
        for (model, render_model) in self.models.iter().zip(self.render_models.iter_mut()) {
            if let Some(matl) = model.find_matl() {
                render_model.recreate_materials(&self.device, &matl.entries, &self.shared);
            }
        }
        for ((model_index, _), entry) in &self.matl_overrides {
            if let Some(render_model) = self.render_models.get_mut(*model_index) {
                render_model.update_material_params(&self.queue, entry, &self.shared);
            }
        }
    }

    fn load_color_lut(&mut self, path: &Path) -> Result<(), String> {
        let nutexb = ssbh_wgpu::NutexbFile::read_from_file(path)
            .map_err(|e| format!("Failed to load color grading LUT {}: {e}", path.display()))?;
        let (_texture, dim) = nutexb_wgpu::create_texture(&nutexb, &self.device, &self.queue)
            .map_err(|e| format!("Failed to create color grading LUT {}: {e:?}", path.display()))?;
        if dim != wgpu::TextureViewDimension::D3 {
            return Err(format!(
                "{} is not a 3D color grading LUT ({}x{}x{} {:?})",
                path.display(),
                nutexb.footer.width,
                nutexb.footer.height,
                nutexb.footer.depth,
                nutexb.footer.image_format
            ));
        }
        self.renderer.update_color_lut(&self.device, &self.queue, &nutexb);
        Ok(())
    }

    fn clear_color_lut(&mut self) {
        self.renderer.reset_color_lut(&self.device, &self.queue);
    }

    fn set_lighting_frame(&mut self, frame: f32) {
        self.lighting_frame = if frame.is_finite() { frame } else { 0.0 };
    }

    /// Upload what the renderer derives from the frame, lighting, pose and camera.
    /// Call before encoding every frame; unchanged values are not uploaded again.
    fn prepare_frame(&mut self) {
        let key = (
            self.lighting_frame.to_bits(),
            self.lighting_serial,
            self.models_serial,
        );
        if self.uploaded_object_key != Some(key) {
            let lighting = self.lighting.as_ref();
            // Drives scrolling and sprite-sheet UVs.
            self.renderer
                .update_current_frame(&self.queue, self.lighting_frame);
            match lighting {
                Some(data) => {
                    self.renderer
                        .update_stage_uniforms(&self.queue, data, self.lighting_frame)
                }
                None => self.renderer.reset_stage_uniforms(&self.queue),
            }
            for render_model in &mut self.render_models {
                render_model.update_per_object(
                    &self.queue,
                    self.lighting_frame,
                    &self.settings,
                    lighting,
                );
            }
            self.uploaded_object_key = Some(key);
        }
        // Drawing means every model is loaded. Loading another one parses it again if needed.
        self.shared.release_shader_code();
        // Bone-parented and billboarded meshes follow the current pose and camera.
        let camera = self.renderer.camera_transforms();
        let skinning = SkinningSettings::default();
        for (model, render_model) in self.models.iter().zip(self.render_models.iter_mut()) {
            if render_model.is_visible {
                render_model.update_per_world(&self.queue, &camera, model.find_skel(), &skinning);
            }
        }
    }

    fn set_bone_order(&mut self, names: &[&str]) {
        self.bone_order_map.clear();
        self.bone_order_map.reserve(self.model_caches.len());
        for cache in &self.model_caches {
            let mut pairs = Vec::new();
            for (input_idx, name) in names.iter().enumerate() {
                if let Some(&bone_idx) = cache.bone_index_by_name.get(*name) {
                    pairs.push((input_idx, bone_idx));
                }
            }
            self.bone_order_map.push(pairs);
        }
    }

    fn set_world_transforms_fast(&mut self, floats: &[f32]) -> Result<(), String> {
        if self.render_models.is_empty() {
            return Ok(());
        }
        if self.bone_order_map.len() != self.render_models.len() {
            // Models were (re)loaded since the last set_bone_order; make the caller
            // resend the order instead of silently freezing the pose.
            return Err("Bone order is stale".into());
        }
        let mat_count = floats.len() / 16;
        for ((render_model, cache), pairs) in self
            .render_models
            .iter_mut()
            .zip(self.model_caches.iter())
            .zip(self.bone_order_map.iter())
        {
            if !render_model.is_visible || cache.rest_inv.is_empty() || pairs.is_empty() {
                continue;
            }
            render_model.apply_world_transforms_fast(&self.queue, &cache.rest_inv, |worlds| {
                for &(src_idx, dst_idx) in pairs {
                    if src_idx < mat_count && dst_idx < worlds.len() {
                        let off = src_idx * 16;
                        worlds[dst_idx] =
                            Mat4::from_cols_array(floats[off..off + 16].try_into().unwrap());
                    }
                }
            });
        }
        Ok(())
    }

    fn set_world_transforms(&mut self, names: &[&str], matrices: &[Mat4]) {
        if self.render_models.is_empty() {
            return;
        }
        for (render_model, cache) in self
            .render_models
            .iter_mut()
            .zip(self.model_caches.iter())
        {
            if !render_model.is_visible || cache.rest_inv.is_empty() {
                continue;
            }
            render_model.apply_world_transforms_fast(&self.queue, &cache.rest_inv, |worlds| {
                for (name, mat) in names.iter().zip(matrices.iter()) {
                    if let Some(&idx) = cache.bone_index_by_name.get(*name) {
                        if idx < worlds.len() {
                            worlds[idx] = *mat;
                        }
                    }
                }
            });
        }
    }

    fn apply_material_anim(&mut self, path: &Path, frame: f32) -> Result<(), String> {
        let path_str = path.to_string_lossy().into_owned();
        if self.material_anim_path != path_str || self.material_anim.is_none() {
            let data = ssbh_data::anim_data::AnimData::from_file(path)
                .map_err(|e| format!("Failed to load material anim {}: {e}", path.display()))?;
            self.material_anim = Some(data);
            self.material_anim_path = path_str;
        }
        let Some(anim) = self.material_anim.as_ref() else {
            return Ok(());
        };
        // Same path SSBH Studio uses: animate_materials then upload uniforms.
        for (model_index, model) in self.models.iter().enumerate() {
            let Some(matl) = model.find_matl() else {
                continue;
            };
            let animated = ssbh_wgpu::animation::animate_materials(anim, frame, &matl.entries);
            let Some(render_model) = self.render_models.get_mut(model_index) else {
                continue;
            };
            for (entry, base) in animated.iter().zip(&matl.entries) {
                let key = (model_index, entry.material_label.clone());
                // animate_materials returns all entries, including unchanged ones.
                // Avoid rebuilding uniforms and queue writes for stable parameters.
                let previous = self.matl_overrides.get(&key).unwrap_or(base);
                if previous == entry {
                    continue;
                }
                self.matl_overrides.insert(key, entry.clone());
                render_model.update_material_params(&self.queue, entry, &self.shared);
            }
        }
        Ok(())
    }

    fn clear_material_anim(&mut self) {
        self.material_anim = None;
        self.material_anim_path.clear();
        self.restore_material_params();
    }

    fn set_custom_vectors(&mut self, labels: &[String], param: &str, values: &[f32]) {
        let mut touched: HashMap<(usize, String), ssbh_data::matl_data::MatlEntryData> =
            HashMap::new();
        for (i, label) in labels.iter().enumerate() {
            let Some(xyzw) = values.get(i * 4..i * 4 + 4) else {
                break;
            };
            let lower = trim_blender_suffix(label).to_ascii_lowercase();
            let norm = normalize_mat_label(label);
            for (model_index, (model, cache)) in
                self.models.iter().zip(self.model_caches.iter()).enumerate()
            {
                let Some(matl) = model.find_matl() else {
                    continue;
                };
                let norm_matches = cache.mat_norm.get(norm.as_str());
                let lower_matches = cache.mat_lower.get(lower.as_str());
                for &entry_idx in norm_matches
                    .into_iter()
                    .flatten()
                    .chain(lower_matches.into_iter().flatten())
                {
                    let entry = &matl.entries[entry_idx];
                    let key = (model_index, entry.material_label.clone());
                    let cloned = self
                        .matl_overrides
                        .entry(key.clone())
                        .or_insert_with(|| entry.clone());
                    if apply_matl_param(cloned, param, xyzw) {
                        touched.insert(key, cloned.clone());
                    }
                }
            }
        }
        for ((model_index, _), cloned) in touched {
            if let Some(render_model) = self.render_models.get_mut(model_index) {
                render_model.update_material_params(&self.queue, &cloned, &self.shared);
            }
        }
    }

    fn restore_material_params(&mut self) {
        self.matl_overrides.clear();
        for (model, render_model) in self.models.iter().zip(self.render_models.iter_mut()) {
            let Some(matl) = model.find_matl() else {
                continue;
            };
            for entry in &matl.entries {
                render_model.update_material_params(&self.queue, entry, &self.shared);
            }
        }
    }

    fn set_model_visible(&mut self, index: usize, visible: bool) {
        if let Some(render_model) = self.render_models.get_mut(index) {
            if visible && !render_model.is_visible {
                render_model.mark_skinning_dirty();
            }
            render_model.is_visible = visible;
        }
    }

    fn set_mesh_visibility(&mut self, names: &[&str], subindices: &[u32], visibles: &[u8]) {
        let count = names.len().min(subindices.len()).min(visibles.len());
        if count == 0 {
            return;
        }
        for (render_model, cache) in self
            .render_models
            .iter_mut()
            .zip(self.model_caches.iter())
        {
            if !render_model.is_visible {
                continue;
            }
            let was_visible: Vec<bool> = render_model.meshes.iter().map(|m| m.is_visible).collect();
            // Apply name-level fallback first, then exact (name, subindex) overrides.
            for i in 0..count {
                if let Some(indices) = cache.mesh_by_name.get(names[i]) {
                    let visible = visibles[i] != 0;
                    for &mesh_idx in indices {
                        render_model.meshes[mesh_idx].is_visible = visible;
                    }
                }
            }
            for i in 0..count {
                if let Some(indices) = cache.mesh_by_name.get(names[i]) {
                    let visible = visibles[i] != 0;
                    let want_sub = subindices[i] as u64;
                    for &mesh_idx in indices {
                        if render_model.meshes[mesh_idx].subindex == want_sub {
                            render_model.meshes[mesh_idx].is_visible = visible;
                        }
                    }
                }
            }
            // Hidden meshes are not skinned, so a mesh that reappears needs the current pose.
            if render_model.meshes.iter().zip(was_visible).any(|(m, was)| m.is_visible && !was) {
                render_model.mark_skinning_dirty();
            }
        }
    }

    fn readback_buffer(&mut self, slot: usize) -> wgpu::Buffer {
        let size = self.output.padded_bpr as u64 * self.height as u64;
        self.output.readbacks[slot]
            .get_or_insert_with(|| {
                self.device.create_buffer(&wgpu::BufferDescriptor {
                    label: Some("ssbh_blender_preview_readback"),
                    size,
                    usage: BufferUsages::COPY_DST | BufferUsages::MAP_READ,
                    mapped_at_creation: false,
                })
            })
            .clone()
    }

    fn unmap_readback(&self, slot: usize) {
        if let Some(buffer) = &self.output.readbacks[slot] {
            buffer.unmap();
        }
    }

    fn wait_pending(&mut self) {
        for i in 0..2 {
            let Some(rx) = self.slots[i].take() else {
                continue;
            };
            let _ = self.device.poll(wgpu::PollType::wait_indefinitely());
            let _ = rx.recv();
            self.unmap_readback(i);
        }
    }

    fn copy_mapped(&mut self, slot: usize, out: &mut [u8]) -> Result<(), String> {
        let padded = self.output.padded_bpr as usize;
        let width = self.width as usize;
        let height = self.height as usize;
        let tight = width * 4;
        let needed = tight * height;
        if out.len() < needed {
            return Err(format!(
                "RGBA buffer too small: need {needed}, got {}",
                out.len()
            ));
        }
        let buffer = self.readback_buffer(slot);
        let mapped = buffer
            .slice(..)
            .get_mapped_range()
            .map_err(|e| format!("Map readback failed: {e}"))?;
        if padded == tight {
            out[..needed].copy_from_slice(&mapped[..needed]);
        } else {
            for y in 0..height {
                let src = y * padded;
                let dst = y * tight;
                out[dst..dst + tight].copy_from_slice(&mapped[src..src + tight]);
            }
        }
        drop(mapped);
        unpremultiply(&mut out[..needed]);
        self.cached.clear();
        self.cached.extend_from_slice(&out[..needed]);
        Ok(())
    }

    fn free_slot(&self) -> Option<usize> {
        (0..2).find(|&i| self.slots[i].is_none())
    }

    fn using_gpu(&self) -> bool {
        #[cfg(windows)]
        {
            self.gpu_share.is_some()
        }
        #[cfg(not(windows))]
        {
            false
        }
    }

    fn submit_gpu_frame(&mut self) -> Result<(), String> {
        self.prepare_frame();
        let mut encoder = self
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("ssbh_blender_preview_gpu"),
            });
        {
            let _pass = self.renderer.render_models(
                &mut encoder,
                &self.output.view,
                &self.render_models,
                self.shared.database(),
                &ModelRenderOptions {
                    draw_floor_grid: false,
                    ..Default::default()
                },
            );
        }
        #[cfg(windows)]
        if let (Some(blit), Some(gpu_view), Some(bg)) = (
            self.unorm_blit.as_ref(),
            self.gpu_view.as_ref(),
            self.gpu_blit_bg.as_ref(),
        ) {
            let mut pass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("ssbh_blender_preview_unorm_blit"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: gpu_view,
                    resolve_target: None,
                    ops: wgpu::Operations {
                        load: wgpu::LoadOp::Clear(wgpu::Color {
                            r: self.clear_rgba[0],
                            g: self.clear_rgba[1],
                            b: self.clear_rgba[2],
                            a: self.clear_rgba[3],
                        }),
                        store: wgpu::StoreOp::Store,
                    },
                    depth_slice: None,
                })],
                depth_stencil_attachment: None,
                occlusion_query_set: None,
                timestamp_writes: None,
                multiview_mask: None,
            });
            pass.set_pipeline(&blit.pipeline);
            pass.set_bind_group(0, bg, &[]);
            pass.draw(0..3, 0..1);
        }
        self.queue.submit([encoder.finish()]);
        #[cfg(windows)]
        if let Some(share) = self.gpu_share.as_mut() {
            share.signal()?;
        }
        Ok(())
    }

    /// Start rendering to the shared GPU texture early (at frame_change_post),
    /// without touching OpenGL or waiting on the GPU fence.
    fn submit_gpu(&mut self) -> Result<(), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        #[cfg(windows)]
        {
            if self.gpu_share.is_none() || self.gpu_view.is_none() {
                return Err("GPU share not initialized".into());
            }
            self.submit_gpu_frame()?;
            self.gpu_presubmitted = true;
            Ok(())
        }
        #[cfg(not(windows))]
        {
            Err("GPU present is Windows-only".into())
        }
    }

    fn present_gl(
        &mut self,
        dest_w: u32,
        dest_h: u32,
        submit: bool,
        wait_presubmitted: bool,
    ) -> Result<(), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        #[cfg(windows)]
        {
            if self.gpu_share.is_none() {
                self.try_attach_gpu_share(self.width, self.height);
            }
            if self.gpu_share.is_none() {
                return Err("GPU present is not available".into());
            }
            self.gpu_share.as_mut().unwrap().ensure_gl()?;
            let must_submit = submit || self.gpu_view.is_none();
            if must_submit {
                self.submit_gpu_frame()?;
            }
            let wait_and_copy = must_submit || wait_presubmitted || self.gpu_presubmitted;
            self.gpu_presubmitted = false;
            let result = self.gpu_share.as_mut().unwrap().present_gl(
                dest_w,
                dest_h,
                wait_and_copy,
            );
            if result.is_err() {
                self.gpu_share = None;
                self.gpu_tex = None;
                self.gpu_view = None;
                self.unorm_blit = None;
                self.gpu_blit_bg = None;
            }
            result
        }
        #[cfg(not(windows))]
        {
            let _ = (dest_w, dest_h, submit, wait_presubmitted);
            Err("GPU present is Windows-only".into())
        }
    }

    fn submit_frame(&mut self) -> Result<(), String> {
        let Some(slot) = self.free_slot() else {
            return Ok(());
        };
        self.prepare_frame();
        let readback = self.readback_buffer(slot);
        let mut encoder = self
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("ssbh_blender_preview"),
            });
        {
            let _pass = self.renderer.render_models(
                &mut encoder,
                &self.output.view,
                &self.render_models,
                self.shared.database(),
                &ModelRenderOptions {
                    draw_floor_grid: false,
                    ..Default::default()
                },
            );
        }
        encoder.copy_texture_to_buffer(
            wgpu::TexelCopyTextureInfo {
                aspect: wgpu::TextureAspect::All,
                texture: &self.output.texture,
                mip_level: 0,
                origin: wgpu::Origin3d::ZERO,
            },
            wgpu::TexelCopyBufferInfo {
                buffer: &readback,
                layout: wgpu::TexelCopyBufferLayout {
                    offset: 0,
                    bytes_per_row: Some(self.output.padded_bpr),
                    rows_per_image: Some(self.height),
                },
            },
            Extent3d {
                width: self.width,
                height: self.height,
                depth_or_array_layers: 1,
            },
        );
        let (sender, receiver) = mpsc::channel();
        encoder.map_buffer_on_submit(
            &readback,
            wgpu::MapMode::Read,
            0..,
            move |result| {
                let _ = sender.send(result);
            },
        );
        self.queue.submit([encoder.finish()]);
        self.slots[slot] = Some(receiver);
        Ok(())
    }

    fn complete_slot(
        &mut self,
        slot: usize,
        out: &mut [u8],
        wait: bool,
    ) -> Result<bool, String> {
        let Some(rx) = self.slots[slot].take() else {
            return Ok(false);
        };
        if !wait {
            let _ = self.device.poll(wgpu::PollType::Poll);
            match rx.try_recv() {
                Ok(Ok(())) => {}
                Ok(Err(err)) => {
                    self.unmap_readback(slot);
                    return Err(format!("Map readback failed: {err:?}"));
                }
                Err(TryRecvError::Empty) => {
                    self.slots[slot] = Some(rx);
                    return Ok(false);
                }
                Err(TryRecvError::Disconnected) => {
                    return Err("Readback channel closed".into());
                }
            }
        } else {
            self.device
                .poll(wgpu::PollType::wait_indefinitely())
                .map_err(|e| format!("GPU poll failed: {e}"))?;
            rx.recv()
                .map_err(|_| "Readback channel closed".to_string())?
                .map_err(|e| format!("Map readback failed: {e:?}"))?;
        }
        self.copy_mapped(slot, out)?;
        self.unmap_readback(slot);
        Ok(true)
    }

    fn complete_pending(&mut self, out: &mut [u8], wait: bool) -> Result<bool, String> {
        for i in 0..2 {
            if self.complete_slot(i, out, false)? {
                return Ok(true);
            }
        }
        if !wait {
            return Ok(false);
        }
        for i in 0..2 {
            if self.slots[i].is_some() {
                return self.complete_slot(i, out, true);
            }
        }
        Ok(false)
    }

    fn poll_frame(&mut self, out: &mut [u8]) -> Result<(u32, u32, bool), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        let got_new = self.complete_pending(out, false)?;
        Ok((self.width, self.height, got_new))
    }

    fn render(&mut self, out: &mut [u8]) -> Result<(u32, u32, bool), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        let needed = self.width as usize * self.height as usize * 4;

        let got_new = self.complete_pending(out, false)?;
        if self.free_slot().is_some() {
            self.submit_frame()?;
        }
        if got_new {
            return Ok((self.width, self.height, true));
        }
        if self.cached.len() == needed {
            return Ok((self.width, self.height, false));
        }

        self.complete_pending(out, true)?;
        if self.free_slot().is_some() {
            self.submit_frame()?;
        }
        Ok((self.width, self.height, true))
    }

    /// Render the current state and block until it is in `out` as floats in 0-1.
    ///
    /// Unlike `render`, never returns an older frame, so the image matches the
    /// camera and pose Blender is drawing. Only the bounding box of covered
    /// pixels is written, tightly packed from `out[0]`; uploading that instead
    /// of the full viewport is most of the saving. Values stay as rendered
    /// (sRGB, premultiplied, real alpha); the viewport shader decodes them.
    /// Returns (x, y, width, height) of the box, top-down; empty when nothing drew.
    fn render_float(&mut self, out: &mut [f32]) -> Result<[u32; 4], String> {
        self.submit_readback()?;
        self.collect_float(out)?
            .ok_or_else(|| "Render was not submitted".to_string())
    }

    /// Start rendering the current state without waiting, so the GPU works
    /// while Blender finishes the frame. Any older pending frame is dropped.
    fn submit_readback(&mut self) -> Result<(), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        self.wait_pending();
        self.submit_frame()
    }

    /// Wait for the submitted frame; None when nothing is pending.
    fn collect_float(&mut self, out: &mut [f32]) -> Result<Option<[u32; 4]>, String> {
        let width = self.width as usize;
        let height = self.height as usize;
        if out.len() < width * height * 4 {
            return Err(format!("Float buffer too small: need {}, got {}", width * height * 4, out.len()));
        }
        let Some(slot) = (0..2).find(|&i| self.slots[i].is_some()) else {
            return Ok(None);
        };
        let rx = self.slots[slot].take().unwrap();
        self.device
            .poll(wgpu::PollType::wait_indefinitely())
            .map_err(|e| format!("GPU poll failed: {e}"))?;
        rx.recv()
            .map_err(|_| "Readback channel closed".to_string())?
            .map_err(|e| format!("Map readback failed: {e:?}"))?;
        let padded = self.output.padded_bpr as usize;
        let rect = {
            let buffer = self.readback_buffer(slot);
            let mapped = buffer
                .slice(..)
                .get_mapped_range()
                .map_err(|e| format!("Map readback failed: {e}"))?;
            let rect = covered_rect(&mapped, padded, width, height);
            let [x, y, w, h] = rect.map(|v| v as usize);
            for row in 0..h {
                let src_start = (y + row) * padded + x * 4;
                let src = &mapped[src_start..src_start + w * 4];
                let dst = &mut out[row * w * 4..(row + 1) * w * 4];
                for (d, &b) in dst.iter_mut().zip(src) {
                    *d = SCALE_U8_TO_F32[b as usize];
                }
            }
            rect
        };
        self.unmap_readback(slot);
        Ok(Some(rect))
    }

    /// Submit the current pose and block until that frame is in `out`.
    fn render_wait(&mut self, out: &mut [u8]) -> Result<(u32, u32, bool), String> {
        if self.render_models.is_empty() {
            return Err("No model loaded".into());
        }
        let _ = self.complete_pending(out, true);
        if self.free_slot().is_none() {
            self.wait_pending();
        }
        self.submit_frame()?;
        if !self.complete_pending(out, true)? {
            return Err("Capture readback failed".into());
        }
        Ok((self.width, self.height, true))
    }
}

impl Drop for Preview {
    fn drop(&mut self) {
        self.wait_pending();
    }
}

fn srgb_to_linear(value: f32) -> f32 {
    if value <= 0.04045 {
        value / 12.92
    } else {
        ((value + 0.055) / 1.055).powf(2.4)
    }
}

fn linear_to_srgb(value: f32) -> f32 {
    if value <= 0.0031308 {
        value * 12.92
    } else {
        1.055 * value.powf(1.0 / 2.4) - 0.055
    }
}

/// Image files store straight alpha, but rendered pixels are linear color times
/// alpha. Without this, soft edges are saved with a dark outline.
fn unpremultiply(pixels: &mut [u8]) {
    for pixel in pixels.chunks_exact_mut(4) {
        match pixel[3] {
            255 => {}
            0 => {
                // Additive glow has color but no coverage. Straight alpha can't add
                // light, so save it as a bright pixel that is as solid as it is bright.
                let peak = pixel[0].max(pixel[1]).max(pixel[2]) as u32;
                if peak < 8 {
                    pixel[..3].fill(0);
                    continue;
                }
                for channel in &mut pixel[..3] {
                    *channel = ((*channel as u32 * 255 + peak / 2) / peak) as u8;
                }
                pixel[3] = peak as u8;
            }
            alpha => {
                let alpha = alpha as f32 / 255.0;
                for channel in &mut pixel[..3] {
                    let linear = srgb_to_linear(*channel as f32 / 255.0) / alpha;
                    *channel = (linear_to_srgb(linear.min(1.0)) * 255.0 + 0.5) as u8;
                }
            }
        }
    }
}

#[cfg(test)]
mod unpremultiply_tests {
    use super::unpremultiply;

    #[test]
    fn restores_edge_color_and_keeps_glow() {
        // White at 50% coverage is stored as sRGB(0.502) = 188.
        let mut pixels = [188, 188, 188, 128, 10, 20, 30, 255, 100, 50, 0, 0, 7, 7, 7, 0];
        unpremultiply(&mut pixels);
        assert!(pixels[0] >= 254, "{pixels:?}");
        assert_eq!(pixels[3], 128);
        assert_eq!(pixels[4..], [10, 20, 30, 255, 255, 128, 0, 100, 0, 0, 0, 0]);
    }
}

/// Bounding box (x, y, w, h) of pixels with visible color or alpha in padded RGBA rows.
/// Uses 64-bit (2-pixel) masked loads to scan uncached readback buffers ~8x faster.
fn covered_rect(pixels: &[u8], padded: usize, width: usize, height: usize) -> [u32; 4] {
    // Any alpha, or additive glow bright enough to see (8/255 is 0.2% linear).
    const VISIBLE_2PX: u64 = 0xFFF8_F8F8_FFF8_F8F8;
    let visible = |px: &[u8]| px[3] != 0 || (px[0] | px[1] | px[2]) >= 8;
    let (mut x0, mut y0, mut x1, mut y1) = (width, height, 0, 0);
    let pairs = width / 2;
    let has_odd = (width & 1) != 0;
    for y in 0..height {
        let row = &pixels[y * padded..y * padded + width * 4];
        let mut first = None;
        for p in 0..pairs {
            let off = p * 8;
            let word = u64::from_le_bytes(row[off..off + 8].try_into().unwrap());
            if (word & VISIBLE_2PX) != 0 {
                first = Some(if visible(&row[off..off + 4]) { p * 2 } else { p * 2 + 1 });
                break;
            }
        }
        if first.is_none() && has_odd && visible(&row[width * 4 - 4..]) {
            first = Some(width - 1);
        }
        let Some(first) = first else {
            continue;
        };
        let mut last = first;
        if has_odd && visible(&row[width * 4 - 4..]) {
            last = width - 1;
        } else {
            for p in (first / 2..pairs).rev() {
                let off = p * 8;
                let word = u64::from_le_bytes(row[off..off + 8].try_into().unwrap());
                if (word & VISIBLE_2PX) != 0 {
                    last = if visible(&row[off + 4..off + 8]) { p * 2 + 1 } else { p * 2 };
                    break;
                }
            }
        }
        x0 = x0.min(first);
        x1 = x1.max(last + 1);
        y0 = y0.min(y);
        y1 = y + 1;
    }
    if x1 <= x0 || y1 <= y0 {
        return [0, 0, 0, 0];
    }
    [x0 as u32, y0 as u32, (x1 - x0) as u32, (y1 - y0) as u32]
}

#[cfg(test)]
mod covered_rect_tests {
    use super::covered_rect;

    #[test]
    fn finds_box_and_ignores_row_padding() {
        // 4x3 image, 20-byte rows (4 bytes of padding with alpha set).
        let mut pixels = vec![0u8; 20 * 3];
        for row in pixels.chunks_exact_mut(20) {
            row[19] = 255;
        }
        pixels[20 + 4 + 3] = 255; // (1, 1)
        pixels[40 + 8 + 3] = 9; // (2, 2)
        assert_eq!(covered_rect(&pixels, 20, 4, 3), [1, 1, 2, 2]);
        assert_eq!(covered_rect(&vec![0u8; 60], 20, 4, 3), [0, 0, 0, 0]);
    }

    #[test]
    fn keeps_visible_glow_without_alpha() {
        let mut pixels = vec![0u8; 16 * 2];
        pixels[4] = 40; // (1, 0) red glow
        pixels[16 + 12] = 3; // (3, 1) too dark to see
        assert_eq!(covered_rect(&pixels, 16, 4, 2), [1, 0, 1, 1]);
    }

    #[test]
    fn handles_odd_width_and_tail_pixel() {
        // 5x2 image, 24-byte padded rows.
        let mut pixels = vec![0u8; 24 * 2];
        for row in pixels.chunks_exact_mut(24) {
            row[23] = 255; // padding byte must be ignored
        }
        pixels[4 * 4 + 3] = 200; // (4, 0) odd tail pixel
        assert_eq!(covered_rect(&pixels, 24, 5, 2), [4, 0, 1, 1]);
        pixels[24 + 3] = 100; // (0, 1)
        assert_eq!(covered_rect(&pixels, 24, 5, 2), [0, 0, 5, 2]);
    }
}

fn trim_blender_suffix(name: &str) -> &str {
    if name.len() >= 4 {
        let (head, tail) = name.split_at(name.len() - 4);
        if tail.as_bytes()[0] == b'.' && tail[1..].bytes().all(|b| b.is_ascii_digit()) {
            return head;
        }
    }
    name
}

#[cfg(test)]
fn labels_match(entry: &str, want: &str) -> bool {
    let entry = trim_blender_suffix(entry);
    let want = trim_blender_suffix(want);
    if entry.eq_ignore_ascii_case(want) {
        return true;
    }
    // Prefix aliases ("Hair" vs "NUB_Hair") normalize to the same label. A plain
    // suffix match is not used: "alp_goku_001" would also hit "def_goku_001" and
    // apply a hair-flash UV scroll to the clothes.
    normalize_mat_label(entry) == normalize_mat_label(want)
}

#[cfg(test)]
mod labels_match_tests {
    use super::labels_match;

    #[test]
    fn matches_aliases_but_not_other_materials_with_same_suffix() {
        assert!(labels_match("NUB_Hair", "Hair"));
        assert!(labels_match("hair", "Hair.001"));
        assert!(labels_match("goku_001", "alp_goku_001"));
        assert!(!labels_match("def_goku_001", "alp_goku_001"));
        assert!(!labels_match("skin_goku_001", "goku_001"));
    }
}

fn normalize_mat_label(name: &str) -> String {
    let trimmed = trim_blender_suffix(name);
    let lower = trimmed.to_ascii_lowercase();
    let mut s = strip_mat_prefix(&lower).to_string();
    for suffix in ["_alp", "alp", "_srt"] {
        if let Some(rest) = s.strip_suffix(suffix) {
            if rest.len() >= 3 {
                s = rest.to_string();
                break;
            }
        }
    }
    // Smash mesh objects: HHair, HBody, HEyeL. Do not strip "Hair" → "air".
    let bytes = trimmed.as_bytes();
    if bytes.len() >= 2
        && (bytes[0] == b'H' || bytes[0] == b'h')
        && bytes[1].is_ascii_uppercase()
        && s.starts_with('h')
        && s.len() > 4
    {
        s = s[1..].to_string();
    }
    s
}

fn strip_mat_prefix(name: &str) -> &str {
    for prefix in ["nub_", "nub", "alp_", "alp"] {
        if let Some(rest) = name.strip_prefix(prefix) {
            if !rest.is_empty() {
                return rest;
            }
        }
    }
    name
}

fn apply_matl_param(
    entry: &mut ssbh_data::matl_data::MatlEntryData,
    param: &str,
    xyzw: &[f32],
) -> bool {
    for vec_param in &mut entry.vectors {
        if param_matches(vec_param.param_id, param) {
            let next = glam::Vec4::new(xyzw[0], xyzw[1], xyzw[2], xyzw[3]);
            if vec_param.data == next {
                return false;
            }
            vec_param.data = next;
            return true;
        }
    }
    for float_param in &mut entry.floats {
        if param_matches(float_param.param_id, param) {
            if float_param.data == xyzw[0] {
                return false;
            }
            float_param.data = xyzw[0];
            return true;
        }
    }
    for bool_param in &mut entry.booleans {
        if param_matches(bool_param.param_id, param) {
            let next = xyzw[0] >= 0.5;
            if bool_param.data == next {
                return false;
            }
            bool_param.data = next;
            return true;
        }
    }
    false
}

fn param_matches(id: ssbh_data::matl_data::ParamId, name: &str) -> bool {
    // ssbh_wgpu animate_materials uses Display (to_string).
    id.to_string() == name || format!("{id:?}") == name
}

fn catch<T>(f: impl FnOnce() -> Result<T, String>) -> Result<T, String> {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(_) => Err("ssbh_blender_preview panicked".into()),
    }
}

unsafe fn preview_mut<'a>(ptr: *mut Preview) -> Result<&'a mut Preview, String> {
    ptr.as_mut().ok_or_else(|| "Null preview handle".into())
}

unsafe fn c_str<'a>(ptr: *const c_char) -> Result<&'a str, String> {
    if ptr.is_null() {
        return Err("Null string".into());
    }
    CStr::from_ptr(ptr)
        .to_str()
        .map_err(|_| "Path is not valid UTF-8".into())
}

#[no_mangle]
pub extern "C" fn ssbh_preview_create() -> *mut Preview {
    clear_error();
    match catch(Preview::new) {
        Ok(preview) => Box::into_raw(Box::new(preview)),
        Err(err) => {
            set_error(err);
            ptr::null_mut()
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_destroy(ptr: *mut Preview) {
    if !ptr.is_null() {
        drop(Box::from_raw(ptr));
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_load_folder(
    ptr: *mut Preview,
    path: *const c_char,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        let path = Path::new(unsafe { c_str(path)? });
        preview.load_folder(path)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_load_extra_folder(
    ptr: *mut Preview,
    path: *const c_char,
    bone_prefix: *const c_char,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        let path = Path::new(unsafe { c_str(path)? });
        let prefix = if bone_prefix.is_null() {
            ""
        } else {
            unsafe { c_str(bone_prefix)? }
        };
        preview.load_extra_folder(path, prefix)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_model_visible(
    ptr: *mut Preview,
    index: u32,
    visible: i32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.set_model_visible(index as usize, visible != 0);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_clear_extra_models(ptr: *mut Preview) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.clear_extra_models();
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_resize(
    ptr: *mut Preview,
    width: u32,
    height: u32,
    scale: f32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.resize(width, height, scale);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_camera(
    ptr: *mut Preview,
    view: *const f32,
    proj: *const f32,
    camera_pos: *const f32,
    width: f32,
    height: f32,
    scale: f32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if view.is_null() || proj.is_null() || camera_pos.is_null() {
            return Err("Null camera pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let view = mat4_from_cols(view);
        let proj = mat4_from_cols(proj);
        let pos = unsafe { std::slice::from_raw_parts(camera_pos, 4) };
        preview.set_camera(
            view,
            proj,
            Vec4::new(pos[0], pos[1], pos[2], pos[3]),
            width,
            height,
            scale,
        );
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_world_transforms(
    ptr: *mut Preview,
    names: *const *const c_char,
    matrices: *const f32,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if count == 0 {
            return Ok(());
        }
        if names.is_null() || matrices.is_null() {
            return Err("Null bone pointer".into());
        }
        let name_ptrs = unsafe { std::slice::from_raw_parts(names, count as usize) };
        let mut bone_names = Vec::with_capacity(count as usize);
        for ptr in name_ptrs {
            bone_names.push(unsafe { c_str(*ptr)? });
        }
        let floats = unsafe { std::slice::from_raw_parts(matrices, count as usize * 16) };
        let mut mats = Vec::with_capacity(count as usize);
        for chunk in floats.chunks_exact(16) {
            let mut cols = [0.0f32; 16];
            cols.copy_from_slice(chunk);
            mats.push(Mat4::from_cols_array(&cols));
        }
        preview.set_world_transforms(&bone_names, &mats);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_bone_order(
    ptr: *mut Preview,
    names: *const *const c_char,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if count == 0 {
            preview.set_bone_order(&[]);
            return Ok(());
        }
        if names.is_null() {
            return Err("Null bone order pointer".into());
        }
        let name_ptrs = unsafe { std::slice::from_raw_parts(names, count as usize) };
        let mut bone_names = Vec::with_capacity(count as usize);
        for p in name_ptrs {
            bone_names.push(unsafe { c_str(*p)? });
        }
        preview.set_bone_order(&bone_names);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_world_transforms_fast(
    ptr: *mut Preview,
    matrices: *const f32,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if count == 0 {
            return Ok(());
        }
        if matrices.is_null() {
            return Err("Null matrix pointer".into());
        }
        let floats = unsafe { std::slice::from_raw_parts(matrices, count as usize * 16) };
        preview.set_world_transforms_fast(floats)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_mesh_transforms(
    handle: *mut Preview,
    model_indices: *const u32,
    names: *const *const c_char,
    subindices: *const u32,
    matrices: *const f32,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(handle)? };
        if count == 0 { return Ok(()); }
        if model_indices.is_null() || names.is_null() || subindices.is_null() || matrices.is_null() {
            return Err("Null mesh transform pointer".into());
        }
        let names = unsafe { std::slice::from_raw_parts(names, count as usize) };
        let subs = unsafe { std::slice::from_raw_parts(subindices, count as usize) };
        let indices = unsafe { std::slice::from_raw_parts(model_indices, count as usize) };
        let values = unsafe { std::slice::from_raw_parts(matrices, count as usize * 16) };
        for (i, name) in names.iter().enumerate() {
            let name = unsafe { c_str(*name)? };
            let matrix = Mat4::from_cols_array(values[i * 16..i * 16 + 16].try_into().unwrap());
            let model_idx = indices[i] as usize;
            let want_sub = subs[i] as u64;
            if let (Some(model), Some(cache)) = (
                preview.render_models.get(model_idx),
                preview.model_caches.get(model_idx),
            ) {
                if let Some(mesh_indices) = cache.mesh_by_name.get(name) {
                    for &mesh_idx in mesh_indices {
                        if model.meshes[mesh_idx].subindex == want_sub {
                            model.set_mesh_object_transform(&preview.queue, mesh_idx, matrix);
                        }
                    }
                }
            }
        }
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => { set_error(err); -1 }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_mesh_visibility(
    ptr: *mut Preview,
    names: *const *const c_char,
    subindices: *const u32,
    visibles: *const u8,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if count == 0 {
            preview.set_mesh_visibility(&[], &[], &[]);
            return Ok(());
        }
        if names.is_null() || subindices.is_null() || visibles.is_null() {
            return Err("Null mesh visibility pointer".into());
        }
        let name_ptrs = unsafe { std::slice::from_raw_parts(names, count as usize) };
        let mut mesh_names = Vec::with_capacity(count as usize);
        for ptr in name_ptrs {
            mesh_names.push(unsafe { c_str(*ptr)? });
        }
        let subindices = unsafe { std::slice::from_raw_parts(subindices, count as usize) };
        let visibles = unsafe { std::slice::from_raw_parts(visibles, count as usize) };
        preview.set_mesh_visibility(&mesh_names, subindices, visibles);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_apply_material_anim(
    ptr: *mut Preview,
    path: *const c_char,
    frame: f32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if path.is_null() {
            preview.clear_material_anim();
            return Ok(());
        }
        let path = PathBuf::from(unsafe { c_str(path)? });
        preview.apply_material_anim(&path, frame)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_custom_vector(
    ptr: *mut Preview,
    labels: *const *const c_char,
    param: *const c_char,
    values: *const f32,
    count: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        if count == 0 {
            preview.restore_material_params();
            return Ok(());
        }
        if labels.is_null() || param.is_null() || values.is_null() {
            return Err("Null custom vector pointer".into());
        }
        let param_name = unsafe { c_str(param) }?.to_owned();
        let name_ptrs = unsafe { std::slice::from_raw_parts(labels, count as usize) };
        let mut mat_labels = Vec::with_capacity(count as usize);
        for ptr in name_ptrs {
            mat_labels.push(unsafe { c_str(*ptr) }?.to_owned());
        }
        let floats = unsafe { std::slice::from_raw_parts(values, count as usize * 4) };
        preview.set_custom_vectors(&mat_labels, &param_name, floats);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_render(
    ptr: *mut Preview,
    out_rgba: *mut u8,
    out_len: usize,
    out_width: *mut u32,
    out_height: *mut u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if out_rgba.is_null() {
            return Err("Null RGBA pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgba, out_len) };
        preview.render(out)
    });
    match result {
        Ok((w, h, is_new)) => {
            if !out_width.is_null() {
                unsafe {
                    *out_width = w;
                }
            }
            if !out_height.is_null() {
                unsafe {
                    *out_height = h;
                }
            }
            if is_new {
                0
            } else {
                1
            }
        }
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_poll(
    ptr: *mut Preview,
    out_rgba: *mut u8,
    out_len: usize,
    out_width: *mut u32,
    out_height: *mut u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if out_rgba.is_null() {
            return Err("Null RGBA pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgba, out_len) };
        preview.poll_frame(out)
    });
    match result {
        Ok((w, h, is_new)) => {
            if !out_width.is_null() {
                unsafe {
                    *out_width = w;
                }
            }
            if !out_height.is_null() {
                unsafe {
                    *out_height = h;
                }
            }
            if is_new {
                0
            } else {
                1
            }
        }
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_using_gpu(ptr: *mut Preview) -> i32 {
    match unsafe { preview_mut(ptr) } {
        Ok(preview) if preview.using_gpu() => 1,
        _ => 0,
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_submit_gpu(ptr: *mut Preview) -> i32 {
    clear_error();
    match catch(|| unsafe { preview_mut(ptr)? }.submit_gpu()) {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_present_gl(
    ptr: *mut Preview,
    dest_width: u32,
    dest_height: u32,
    submit: i32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.present_gl(
            dest_width,
            dest_height,
            submit & 1 != 0,
            submit & 4 != 0,
        )
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            let fallback = err.contains("not available")
                || err.contains("wgl")
                || err.contains("WGL")
                || err.contains("GPU present");
            set_error(err);
            if fallback {
                1
            } else {
                -1
            }
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_clear_color(
    ptr: *mut Preview,
    r: f32,
    g: f32,
    b: f32,
    a: f32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.set_clear_color(r as f64, g as f64, b as f64, a as f64);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_load_lighting(
    ptr: *mut Preview,
    path: *const c_char,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        let path = Path::new(unsafe { c_str(path)? });
        preview.load_lighting(path)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_clear_lighting(ptr: *mut Preview) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.clear_lighting();
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_load_stage_cube_map(ptr: *mut Preview, path: *const c_char) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        let path = Path::new(unsafe { c_str(path)? });
        preview.load_stage_cube_map(path)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_clear_stage_cube_map(ptr: *mut Preview) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.clear_stage_cube_map();
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_load_color_lut(ptr: *mut Preview, path: *const c_char) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        let path = Path::new(unsafe { c_str(path)? });
        preview.load_color_lut(path)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_clear_color_lut(ptr: *mut Preview) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.clear_color_lut();
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_set_lighting_frame(
    ptr: *mut Preview,
    frame: f32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let preview = unsafe { preview_mut(ptr)? };
        preview.set_lighting_frame(frame);
        Ok(())
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub extern "C" fn ssbh_preview_rest_mesh_transforms() -> i32 {
    1
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_submit_readback(ptr: *mut Preview) -> i32 {
    clear_error();
    match catch(|| unsafe { preview_mut(ptr)? }.submit_readback()) {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

/// 0 = frame written, 1 = nothing was pending, -1 = error.
#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_collect_float(
    ptr: *mut Preview,
    out_rgba: *mut f32,
    out_len: usize,
    out_rect: *mut u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if out_rgba.is_null() || out_rect.is_null() {
            return Err("Null output pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgba, out_len) };
        preview.collect_float(out)
    });
    match result {
        Ok(Some(rect)) => {
            unsafe { std::ptr::copy_nonoverlapping(rect.as_ptr(), out_rect, 4) };
            0
        }
        Ok(None) => 1,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_render_float(
    ptr: *mut Preview,
    out_rgba: *mut f32,
    out_len: usize,
    out_rect: *mut u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if out_rgba.is_null() || out_rect.is_null() {
            return Err("Null output pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgba, out_len) };
        preview.render_float(out)
    });
    match result {
        Ok(rect) => {
            unsafe { std::ptr::copy_nonoverlapping(rect.as_ptr(), out_rect, 4) };
            0
        }
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_render_wait(
    ptr: *mut Preview,
    out_rgba: *mut u8,
    out_len: usize,
    out_width: *mut u32,
    out_height: *mut u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if out_rgba.is_null() {
            return Err("Null RGBA pointer".into());
        }
        let preview = unsafe { preview_mut(ptr)? };
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgba, out_len) };
        preview.render_wait(out)
    });
    match result {
        Ok((w, h, is_new)) => {
            if !out_width.is_null() {
                unsafe {
                    *out_width = w;
                }
            }
            if !out_height.is_null() {
                unsafe {
                    *out_height = h;
                }
            }
            if is_new {
                0
            } else {
                1
            }
        }
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

/// 1080p cap used for clipboard GIFs in SSBH Editor.
const GIF_CAPTURE_WIDTH: u32 = 1920;
const GIF_CAPTURE_HEIGHT: u32 = 1080;
const GIF_ENCODER_SPEED: i32 = 10;

struct GifSession {
    encoder: GifEncoder<BufWriter<File>>,
    delay: Delay,
    width: u32,
    height: u32,
}

static GIF_SESSION: Mutex<Option<GifSession>> = Mutex::new(None);

fn gif_session() -> Result<std::sync::MutexGuard<'static, Option<GifSession>>, String> {
    GIF_SESSION
        .lock()
        .map_err(|_| "GIF encoder lock poisoned".into())
}

fn fit_gif_frame(image: RgbaImage) -> RgbaImage {
    let (width, height) = image.dimensions();
    if width <= GIF_CAPTURE_WIDTH && height <= GIF_CAPTURE_HEIGHT {
        return image;
    }
    let scale = (GIF_CAPTURE_WIDTH as f32 / width as f32)
        .min(GIF_CAPTURE_HEIGHT as f32 / height as f32);
    let new_w = ((width as f32 * scale).round() as u32).max(1);
    let new_h = ((height as f32 * scale).round() as u32).max(1);
    image::imageops::resize(&image, new_w, new_h, image::imageops::FilterType::Triangle)
}

fn gif_begin(path: &Path, delay_ms: u32, speed: i32) -> Result<(), String> {
    let mut slot = gif_session()?;
    *slot = None;
    let file = File::create(path).map_err(|e| format!("Error creating file {path:?}: {e}"))?;
    let speed = if speed <= 0 { GIF_ENCODER_SPEED } else { speed };
    let mut encoder = GifEncoder::new_with_speed(BufWriter::new(file), speed);
    encoder
        .set_repeat(Repeat::Infinite)
        .map_err(|e| format!("Error configuring GIF encoder: {e}"))?;
    let delay_ms = delay_ms.max(1);
    *slot = Some(GifSession {
        encoder,
        delay: Delay::from_numer_denom_ms(delay_ms, 1),
        width: 0,
        height: 0,
    });
    Ok(())
}

fn gif_add_frame(rgba: &[u8], width: u32, height: u32) -> Result<(), String> {
    let needed = width as usize * height as usize * 4;
    if rgba.len() < needed {
        return Err(format!(
            "GIF frame buffer too small: need {needed}, got {}",
            rgba.len()
        ));
    }
    let raw = RgbaImage::from_raw(width, height, rgba[..needed].to_vec())
        .ok_or_else(|| "Invalid GIF frame buffer".to_owned())?;
    let mut image = fit_gif_frame(raw);
    // GIF pixels are either visible or transparent.
    for pixel in image.pixels_mut() {
        pixel[3] = if pixel[3] < 128 { 0 } else { 255 };
    }
    let mut slot = gif_session()?;
    let session = slot.as_mut().ok_or_else(|| "GIF encoder is not active".to_owned())?;
    if session.width == 0 {
        session.width = image.width();
        session.height = image.height();
    } else if image.dimensions() != (session.width, session.height) {
        image = image::imageops::resize(
            &image,
            session.width,
            session.height,
            image::imageops::FilterType::Triangle,
        );
    }
    let delay = session.delay;
    let frame = Frame::from_parts(image, 0, 0, delay);
    session
        .encoder
        .encode_frame(frame)
        .map_err(|e| format!("Error encoding GIF frame: {e}"))?;
    Ok(())
}

fn gif_finish() -> Result<(), String> {
    let mut slot = gif_session()?;
    let session = slot.take().ok_or_else(|| "GIF encoder is not active".to_owned())?;
    drop(session.encoder);
    Ok(())
}

fn gif_cancel() {
    if let Ok(mut slot) = gif_session() {
        *slot = None;
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_gif_begin(
    path: *const c_char,
    delay_ms: u32,
    speed: i32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        let path = PathBuf::from(unsafe { c_str(path)? });
        gif_begin(&path, delay_ms, speed)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_gif_add_frame(
    rgba: *const u8,
    len: usize,
    width: u32,
    height: u32,
) -> i32 {
    clear_error();
    let result = catch(|| {
        if rgba.is_null() {
            return Err("Null RGBA pointer".into());
        }
        let pixels = unsafe { std::slice::from_raw_parts(rgba, len) };
        gif_add_frame(pixels, width, height)
    });
    match result {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_gif_finish() -> i32 {
    clear_error();
    match catch(gif_finish) {
        Ok(()) => 0,
        Err(err) => {
            set_error(err);
            -1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ssbh_preview_gif_cancel() -> i32 {
    gif_cancel();
    0
}

#[no_mangle]
pub extern "C" fn ssbh_preview_last_error() -> *const c_char {
    match LAST_ERROR.lock() {
        Ok(slot) => slot
            .as_ref()
            .map(|s| s.as_ptr())
            .unwrap_or(ptr::null()),
        Err(_) => ptr::null(),
    }
}

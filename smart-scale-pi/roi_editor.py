"""Operator-only polygon editor; no camera acquisition, model, cart or payment IO."""
import hashlib
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageDraw
from roi import apply_roi, pixel_points, polygon_mask, validate_config

LABELS = ('TL', 'TR', 'BR', 'BL')
COLORS = {'Trắng (giữ màu mask cũ)': [255,255,255], 'Xám 114 (padding YOLO)': [114,114,114],
          'Đen (chỉ chọn sau khi xem ảnh)': [0,0,0]}


def tk_photo(tk, image):
    """Tk8.6 PNG bridge; does not require the optional Pillow ImageTk package."""
    stream=BytesIO();image.save(stream,format='PNG')
    return tk.PhotoImage(data=base64.b64encode(stream.getvalue()).decode('ascii'),format='png')


def candidate_config(points, size, color=(255,255,255), padding=0):
    w,h = size
    return validate_config(dict(version=1,mode='polygon_crop',frame_size=[w,h],
        points=[[float(x)/(w-1),float(y)/(h-1)] for x,y in points],
        mask_color=list(color),padding_px=padding))


def shaded_overlay(rgb, config):
    mask=polygon_mask(config,rgb.size)
    dim=Image.blend(rgb.convert('RGB'),Image.new('RGB',rgb.size,'#243c35'),.65)
    result=Image.composite(rgb,dim,mask)
    draw=ImageDraw.Draw(result);points=pixel_points(config,rgb.size)
    draw.line(points+[points[0]],fill='#00f59b',width=2)
    for label,(x,y) in zip(LABELS,points):
        draw.ellipse((x-5,y-5,x+5,y+5),fill='#ff4545')
        draw.text((x+7,y+5),f'{label} {x},{y}',fill='#ff4545')
    return result


def exact_preview(rgb, config, directory):
    """Only installed worker preprocessing; output files never modify live ROI."""
    from ai_service import AI_PYTHON
    folder=Path(tempfile.mkdtemp(prefix='preview-',dir=directory))
    crop=apply_roi(rgb,config)
    crop.save(folder/'candidate.jpg',format='JPEG')  # Same Pillow defaults as camera_service.
    shaded_overlay(rgb,config).save(folder/'overlay.png')
    (folder/'candidate-roi.json').write_text(json.dumps(config,indent=2))
    output=folder/'yolo-input.png'
    subprocess.run([AI_PYTHON,str(Path(__file__).with_name('roi_yolo_preview.py')),
                    str(folder/'candidate.jpg'),str(output)],capture_output=True,text=True,check=True,timeout=90)
    return output


def config_digest(path):
    path=Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def save_confirmed(config, path, expected_digest):
    """Backup exact previous bytes, reject stale editor, then atomic durable save."""
    validate_config(config)
    path=Path(path)
    if config_digest(path)!=expected_digest:
        raise ValueError('ROI đã thay đổi từ lúc mở công cụ. Hủy và mở lại để tránh ghi đè.')
    backup=None
    if path.exists():
        backup=path.with_name(path.name+f'.before-{time.time_ns()}.json')
        with backup.open('xb') as stream:
            stream.write(path.read_bytes());stream.flush();os.fsync(stream.fileno())
    fd,name=tempfile.mkstemp(prefix=path.name+'.',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(config,stream,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
        parent=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(parent)
        finally:os.close(parent)
    finally:
        if os.path.exists(name):os.unlink(name)  # Only this call's temporary file.
    return backup


def edit_roi(rgb, existing, directory):
    """Click/drag original frame; Save requires exact preview of current candidate."""
    import tkinter as tk
    from tkinter import ttk, messagebox

    try:
        root=tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError('Không mở được cửa sổ. Chạy công cụ trong Terminal desktop Pi/VNC có DISPLAY, không phải SSH thuần.') from exc
    root.title('Smart Scale — chọn đường viền mặt cân (không tự lưu)')
    root.geometry(f'{min(1000,root.winfo_screenwidth()-40)}x{min(740,root.winfo_screenheight()-80)}')
    root.columnconfigure(0,weight=1);root.rowconfigure(0,weight=1)
    canvas=tk.Canvas(root,background='#263b34',highlightthickness=0);canvas.grid(row=0,column=0,sticky='nsew')
    panel=ttk.Frame(root,padding=12);panel.grid(row=0,column=1,sticky='ns')
    status=tk.StringVar(value='Ảnh chụp một lần. Chọn/kéo TL → TR → BR → BL; không đoán góc bị khuất.')
    ttk.Label(root,textvariable=status,wraplength=920).grid(row=1,column=0,columnspan=2,sticky='ew',padx=12,pady=10)
    view=tk.StringVar(value='overlay');color=tk.StringVar(value=next(iter(COLORS)));padding=tk.IntVar(value=0)
    points=pixel_points(existing,rgb.size) if existing and existing.get('frame_size')==list(rgb.size) else []
    result=None;drag=None;geometry=(1,0,0);photo=None;verified=None;exact_image=None;future=None
    pool=ThreadPoolExecutor(max_workers=1)
    coords=tk.StringVar();note=tk.StringVar(value='Mask mặc định trắng như cấu hình cũ. Hãy so sánh với xám114 trên ảnh thật.')
    ttk.Label(panel,text=f'Ảnh gốc: {rgb.width} × {rgb.height}',font=('',12,'bold')).pack(anchor='w',pady=4)
    ttk.Label(panel,textvariable=coords,justify='left').pack(anchor='w',pady=10)
    def candidate():return candidate_config(points,rgb.size,COLORS[color.get()],padding.get())
    def signature():return json.dumps(candidate(),sort_keys=True)
    def redraw(*_):
        nonlocal photo,geometry
        coords.set('\n'.join(f'{label}: '+(f'{points[i][0]}, {points[i][1]}' if i<len(points) else 'chưa chọn') for i,label in enumerate(LABELS)))
        image=rgb
        try:
            cfg=candidate()
            if view.get()=='overlay':image=shaded_overlay(rgb,cfg)
            elif view.get()=='crop':image=apply_roi(rgb,cfg)
            elif view.get()=='yolo':
                if exact_image is not None and verified==signature():image=exact_image
                else:status.set('Bấm Tạo input YOLO để xem đúng ảnh preprocessing của các điểm hiện tại.')
        except (ValueError,tk.TclError) as exc:
            if len(points)==4:status.set(str(exc))
        w,h=max(1,canvas.winfo_width()),max(1,canvas.winfo_height())
        scale=min(w/image.width,h/image.height);sw,sh=max(1,round(image.width*scale)),max(1,round(image.height*scale))
        x,y=(w-sw)//2,(h-sh)//2;geometry=(scale,x,y)
        photo=tk_photo(tk,image.resize((sw,sh),Image.Resampling.BILINEAR))
        canvas.delete('all');canvas.create_image(x,y,anchor='nw',image=photo)
        if view.get() in {'original','overlay'}:
            for i,(px,py) in enumerate(points):
                cx,cy=x+px*scale,y+py*scale
                canvas.create_oval(cx-6,cy-6,cx+6,cy+6,fill='#ff4545')
                canvas.create_text(cx+10,cy+10,text=LABELS[i],fill='yellow',anchor='nw')
            if len(points)>1:
                line=points+[points[0]] if len(points)==4 else points
                canvas.create_line(*[v for px,py in line for v in (x+px*scale,y+py*scale)],fill='#00ff99',width=2)
    def location(event):
        scale,x,y=geometry
        return (max(0,min(rgb.width-1,round((event.x-x)/scale))),max(0,min(rgb.height-1,round((event.y-y)/scale))))
    def press(event):
        nonlocal drag
        if view.get() not in {'original','overlay'}:return
        scale,x,y=geometry
        if not (x <= event.x < x+rgb.width*scale and y <= event.y < y+rgb.height*scale):return
        p=location(event)
        drag=next((i for i,q in enumerate(points) if (p[0]-q[0])**2+(p[1]-q[1])**2<(18/geometry[0])**2),None)
        if drag is None and len(points)<4:points.append(p);drag=len(points)-1
        redraw()
    def motion(event):
        if drag is not None and view.get() in {'original','overlay'}:points[drag]=location(event);redraw()
    def release(_event):
        nonlocal drag
        drag=None
    def reset():
        points.clear();view.set('overlay');status.set('Chọn lại bốn góc TL → TR → BR → BL.');redraw()
    def preview():
        nonlocal future
        if future is not None:return
        try:cfg=candidate();key=signature()
        except (ValueError,tk.TclError) as exc:messagebox.showerror('Điểm chưa hợp lệ',str(exc));return
        status.set('Đang tạo preview bằng preprocessing thật (không chạy model/camera). Có thể mất đến90giây.')
        future=pool.submit(exact_preview,rgb.copy(),cfg,directory)
        def poll():
            nonlocal future,verified,exact_image
            if not future.done():root.after(100,poll);return
            try:
                path=future.result()
                exact_image=Image.open(path).convert('RGB');verified=key;view.set('yolo')
                status.set(f'Input YOLO: {path}. Ảnh640×640 RGB; tensorfloat32 /255. Điểm đổi thì cần tạo lại.')
            except Exception as exc:
                status.set('Không tạo được input YOLO: '+str(exc));verified=None
            future=None;redraw()
        root.after(100,poll)
    def save():
        nonlocal result
        try:cfg=candidate()
        except (ValueError,tk.TclError) as exc:messagebox.showerror('ROI chưa hợp lệ',str(exc));return
        if verified!=signature():messagebox.showwarning('Cần xem input trước','Bấm Tạo input YOLO và kiểm tra ảnh với bộ điểm/màu/padding hiện tại trước khi lưu.');return
        if messagebox.askyesno('Xác nhận ROI mới',f'Lưu 4 góc đã chọn?\nMaskRGB: {cfg["mask_color"]}; mở rộng: {cfg["padding_px"]}px.\nCấu hình cũ được sao lưu. Không warp/resize trước YOLO.\nSau đó cần kiểm tra sản phẩm sát mép và nhô khỏi cân.'):
            result=cfg;root.destroy()
    ttk.Label(panel,text='Chế độ xem').pack(anchor='w',pady=(8,0))
    for key,label in [('original','Ảnh gốc / kéo điểm'),('overlay','Đường viền + phủ bên ngoài'),('crop','Mask/crop trước JPEG'),('yolo','Input YOLO640×640')]:
        ttk.Radiobutton(panel,text=label,variable=view,value=key,command=redraw).pack(anchor='w',pady=3)
    ttk.Label(panel,text='Màu ngoài polygon (RGB)').pack(anchor='w',pady=(12,3))
    choice=ttk.Combobox(panel,textvariable=color,values=list(COLORS),state='readonly',width=30);choice.pack();choice.bind('<<ComboboxSelected>>',redraw)
    ttk.Label(panel,text='Mở rộng ROI (px; mặc định0)').pack(anchor='w',pady=(12,3))
    ttk.Spinbox(panel,from_=0,to=32,textvariable=padding,width=8,command=redraw).pack(anchor='w')
    ttk.Label(panel,textvariable=note,wraplength=240).pack(anchor='w',pady=12)
    for label,command in [('Tạo input YOLO (không inference)',preview),('Reset điểm',reset),('Lưu…',save),('Hủy / giữ cấu hình cũ',root.destroy)]:
        ttk.Button(panel,text=label,command=command).pack(fill='x',pady=5,ipady=6)
    canvas.bind('<ButtonPress-1>',press);canvas.bind('<B1-Motion>',motion);canvas.bind('<ButtonRelease-1>',release)
    canvas.bind('<Configure>',redraw)
    try:root.mainloop()
    finally:pool.shutdown(wait=False,cancel_futures=True)
    return result

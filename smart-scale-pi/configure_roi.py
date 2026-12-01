"""Edit four real tray corners; no configuration write before operator confirmation."""
import argparse
from contextlib import nullcontext
import logging
from pathlib import Path
import time

from PIL import Image
from roi import CONFIG_PATH, apply_roi, load_config, overlay
from roi_editor import (candidate_config, config_digest, edit_roi, exact_preview,
                        save_confirmed, shaded_overlay)
from camera_session import camera_session


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture-only',action='store_true',help='Export current view; never save config')
    parser.add_argument('--image',type=Path,help='Existing full-frame RGB image instead of camera (offline review)')
    parser.add_argument('--points',help="Full-frame pixels TL TR BR BL: 'x,y x,y x,y x,y'")
    parser.add_argument('--confirm-save',action='store_true',help='Explicit CLI confirmation with --points, after exact preview succeeds')
    parser.add_argument('--mask',choices=['white','gray114','black'],default='white')
    parser.add_argument('--padding-px',type=int,default=0)
    parser.add_argument('--config',type=Path,default=CONFIG_PATH)
    parser.add_argument('--output-dir',type=Path,default=Path('calibration/roi')/str(time.time_ns()))
    args=parser.parse_args()
    if args.capture_only and (args.points or args.confirm_save):parser.error('--capture-only cannot save/select points')
    if args.confirm_save and not args.points:parser.error('--confirm-save requires explicit --points')
    # No camera import/start for --help or offline --image. Lock the entire edit
    # session so the normal kiosk cannot start while candidate geometry is saved.
    context=nullcontext() if args.image and args.capture_only else camera_session(collector=True)
    with context:
        expected=config_digest(args.config)
        if args.image:
            with Image.open(args.image) as image:rgb=image.convert('RGB')
        else:
            from camera_service import CameraService
            camera=CameraService()
            try:
                camera.start();time.sleep(2);rgb=camera.capture_full_frame()
            finally:camera.close()
        args.output_dir.mkdir(parents=True,exist_ok=True)
        rgb.save(args.output_dir/'roi_full_frame.png')
        existing=load_config(args.config)
        overlay(rgb,existing).save(args.output_dir/'roi_current_overlay.png')
        try:apply_roi(rgb,existing).save(args.output_dir/'roi_current_crop.png')
        except ValueError as exc:logging.warning('Current config needs reselection: %s',exc)
        candidate=None
        if args.points:
            points=[tuple(float(v) for v in p.split(',')) for p in args.points.split()]
            if len(points)!=4 or any(len(p)!=2 for p in points):raise ValueError('Exactly four x,y points required')
            colors={'white':[255,255,255],'gray114':[114,114,114],'black':[0,0,0]}
            candidate=candidate_config(points,rgb.size,colors[args.mask],args.padding_px)
            shaded_overlay(rgb,candidate).save(args.output_dir/'roi_candidate_overlay.png')
            apply_roi(rgb,candidate).save(args.output_dir/'roi_candidate_crop.png')
            if args.confirm_save:exact_preview(rgb,candidate,args.output_dir)
            else:candidate=None;print('Preview only. Config unchanged; use GUI Save or explicit --confirm-save.')
        elif not args.capture_only:
            candidate=edit_roi(rgb,existing,args.output_dir)
        if candidate is not None:
            backup=save_confirmed(candidate,args.config,expected)
            print(f'ROI saved: {args.config.resolve()}\nExact previous backup: {backup}')
        else:print('ROI configuration unchanged.')
        print(f'Images: {args.output_dir.resolve()}')


if __name__=='__main__':
    logging.basicConfig(level=logging.INFO)
    try:main()
    except (ValueError,RuntimeError,OSError) as exc:
        logging.error('ROI tool stopped; verify config/backup: %s',exc)
        raise SystemExit(1) from exc
